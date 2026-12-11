"""The names a namespace's current definitions disagree on. Pure.

A claim is a live namespace-wide `definition` row under a `definition/` key, with valid
names and not labelled `high`, shared or not. A dispute is two or more claims that hold a
name and whose text is not all equal: the folded `body` when it is a string, else the
served hash of the whole value. Case, spacing, aliases and any other field make none.

A claim may declare the scope it applies to: its value's `applies_to`, an object of
`team`, `product` or both. Two claims are separated when both declare one of those keys
with different values, and a dispute whose differing claims are all separated reads as
`alternatives`: definitions for different teams or products, with none to correct.

An administrator may record that two claims both apply. The record holds the content hash
each claim served when it was made, and counts for the pair only while both claims still
serve that hash: an edit to either leaves the pair open again. A dispute whose differing
claims are each separated or so recorded, with at least one pair recorded, reads as
`allowed`.

An administrator may instead confirm that two claims disagree. That record holds the same
two hashes and counts on the same terms, prefers neither claim and lets neither stand: a
dispute whose open pairs are each allowed or confirmed, with at least one confirmed, reads
as `confirmed`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from typing import Any, Literal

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

# The keys of `applies_to` that are read, in the order a claim serves them.
SCOPE_KEYS = ("team", "product")
# The longest `applies_to` value that is read, in characters as written.
SCOPE_VALUE_CHARS = 64

# A dispute's states. `suspected`: its definitions may contradict each other.
State = Literal["suspected", "alternatives", "allowed", "confirmed"]
SUSPECTED: State = "suspected"
ALTERNATIVES: State = "alternatives"
ALLOWED: State = "allowed"
# An administrator looked and recorded that the definitions disagree.
CONFIRMED: State = "confirmed"
# The states that record that a dispute's definitions both stand: nothing waits for a
# person. A state outside this set, one added later included, is unresolved.
BOTH_STAND: frozenset[State] = frozenset({ALTERNATIVES, ALLOWED})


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
    # The scope the definition declares: each of `SCOPE_KEYS` its `applies_to` holds, with
    # the value as written, trimmed. Empty when it declares none.
    applies_to: tuple[tuple[str, str], ...]
    # The same keys with each value folded as a name is: what two scopes are compared on.
    scope: tuple[tuple[str, str], ...]
    # The head's writer (`human:<subject>` or `process:<subject>`), how its content
    # entered memory, and the resource it was lifted from ('' when none), as stored.
    actor: str
    source_class: str
    source_resource_id: str


@dataclass(frozen=True)
class Dispute:
    names: tuple[str, ...]  # folded, sorted: every name exactly these claims hold
    claims: tuple[Claim, ...]  # two or more, by key


# What an administrator recorded about two definitions: that both apply, or that they
# disagree.
Decision = Literal["allow", "confirm"]


@dataclass(frozen=True)
class PairException:
    """A recorded decision about the definitions under two keys, with the content hash
    each one served when it was recorded."""

    memory_key_a: str  # sorts before memory_key_b
    memory_key_b: str
    content_sha256_a: str
    content_sha256_b: str
    allowed_at: datetime
    allowed_by: str
    reason: str
    decision: Decision = "allow"


def recorded_decision(content: tuple[str, str], confirmed: tuple[str, str]) -> Decision | None:
    """What a row of the pair table decides about two definitions, from its two content
    hashes and its two confirmed hashes: an allow holds both content hashes and no
    confirmed hash, a confirmation both confirmed hashes and no content hash. Any other
    row decides nothing: one without hashes is an exception by key, and one that holds
    some of both kinds is read as nothing."""
    if all(content) and not any(confirmed):
        return "allow"
    if all(confirmed) and not any(content):
        return "confirm"
    return None


def pair_of(key: str, other: str) -> tuple[str, str]:
    """Two keys in the order an exception stores them."""
    return (key, other) if key < other else (other, key)


def holds(exception: PairException, claims: Mapping[str, Claim]) -> bool:
    """Whether the decision counts for its pair among `claims` (by key): both keys are
    claims that serve the hash it recorded. An empty hash is the hash of no text, so a
    pair recorded without hashes decides nothing."""
    a, b = claims.get(exception.memory_key_a), claims.get(exception.memory_key_b)
    if a is None or b is None:
        return False
    return (a.content_sha256, b.content_sha256) == (
        exception.content_sha256_a,
        exception.content_sha256_b,
    )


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
    actor: str,
    source_class: str,
    source_resource_id: str,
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
    declared = _declared_scope(value.get("applies_to"))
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
        applies_to=tuple((key, written) for key, written, _ in declared),
        scope=tuple((key, folded) for key, _, folded in declared),
        actor=actor,
        source_class=source_class,
        source_resource_id=source_resource_id,
    )


def _declared_scope(applies_to: Any) -> list[tuple[str, str, str]]:
    """The scope an `applies_to` declares, as `(key, written, folded)` in the order of
    `SCOPE_KEYS`. Empty when it is not an object of those keys alone with string values of
    at most `SCOPE_VALUE_CHARS` characters, so a misspelled key separates nothing; a value
    that folds to nothing declares nothing for its key."""
    if not isinstance(applies_to, dict) or not set(applies_to) <= set(SCOPE_KEYS):
        return []
    values = applies_to.values()
    if not all(isinstance(v, str) and len(v) <= SCOPE_VALUE_CHARS for v in values):
        return []
    read = [(key, applies_to[key]) for key in SCOPE_KEYS if key in applies_to]
    return [(key, v.strip(), folded) for key, v in read if (folded := fold_name(v))]


def separated(a: Claim, b: Claim) -> bool:
    """Whether both claims declare one scope key with different values. A key only one
    of them declares separates nothing."""
    theirs = dict(b.scope)
    return any(key in theirs and theirs[key] != value for key, value in a.scope)


def dispute_state(
    claims: Sequence[Claim],
    *,
    checks: int,
    allowed: Set[tuple[str, str]] = frozenset(),
    confirmed: Set[tuple[str, str]] = frozenset(),
) -> tuple[State, int]:
    """A dispute's state and the pair checks it took, at most `checks`. `allowed` holds
    the key pairs (`pair_of`) a current decision lets both apply, `confirmed` the ones a
    current confirmation covers. `SUSPECTED` at the first two of `claims` whose text
    differs that are neither separated, allowed nor confirmed, and when `checks` end
    before the last pair is looked at. Otherwise `CONFIRMED` when a differing pair that
    nothing separates is confirmed, `ALLOWED` when one is allowed and none confirmed, and
    `ALTERNATIVES` when every differing pair is separated."""
    spent = 0
    excepted = disagreed = False
    for a, b in combinations(claims, 2):
        if spent == checks:
            return SUSPECTED, spent
        spent += 1
        if a.text == b.text or separated(a, b):
            continue
        pair = pair_of(a.memory_key, b.memory_key)
        if pair in allowed:
            excepted = True
        elif pair in confirmed:
            disagreed = True
        else:
            return SUSPECTED, spent
    if disagreed:
        return CONFIRMED, spent
    return (ALLOWED if excepted else ALTERNATIVES), spent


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
