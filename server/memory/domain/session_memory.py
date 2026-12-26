"""What a coding session was served of memory, and what became of it: whether each memory
is still what the session saw, and what the session's runs reported of it. Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.temporal_sql import SERVED_STATUSES

CURRENT = "current"
CHANGED = "changed"
DELETED = "deleted"
# What a run reports of a memory, strongest first: a serving shows one.
OUTCOMES = ("misled", "used", "likely_used")

# One memory key of one namespace.
Key = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Serving:
    """One memory in one answer."""

    namespace: str
    memory_key: str
    answer: str  # its request id, or '@' and the second it was served in without one
    request_id: str
    served_at: datetime
    operation: str
    version: int
    content_sha256: str  # '' when the receipt withholds it
    runs: tuple[str, ...]
    own: bool  # served to the caller

    @property
    def key(self) -> Key:
        return self.namespace, self.memory_key


@dataclass(frozen=True, slots=True)
class Head:
    """The newest row of one writer's memory at a key."""

    memory_id: str
    version: int
    status: str
    content_sha256: str
    gone: bool  # deleted or expired
    pinned: bool
    verified: bool


@dataclass(frozen=True, slots=True)
class Signal:
    """What a run reported of a memory, and when."""

    namespace: str
    memory_id: str
    outcome: str  # one of OUTCOMES
    at: datetime


@dataclass(frozen=True, slots=True)
class ServedNow:
    """A serving as the receipt shows it."""

    serving: Serving
    since: str  # CURRENT, CHANGED, DELETED, or '' when it cannot be told
    pinned: bool
    verified: bool
    outcome: str  # one of OUTCOMES, or '' for no signal


def head_of(serving: Serving, heads: Sequence[Head]) -> Head | None:
    """The live head of the serving's key that holds the text it served, else the newest
    live one: writers of one key each have a head."""
    live = [h for h in heads if not h.gone]
    same = [h for h in live if _same_text(serving, h)]
    return max(same or live, key=lambda h: h.version, default=None)


def since_of(serving: Serving, heads: Sequence[Head]) -> str:
    """What happened to the memory since it was served."""
    head = head_of(serving, heads)
    if head is None:
        return DELETED
    if not is_content_hash(serving.content_sha256):
        # No text to compare. The same version is the same text; another one proves no
        # change, since a pin and a verification write a new version too.
        return CURRENT if head.version == serving.version > 0 else ""
    if not _same_text(serving, head):
        return CHANGED
    return CURRENT if head.status in SERVED_STATUSES else CHANGED


def _same_text(serving: Serving, head: Head) -> bool:
    sha = serving.content_sha256
    return is_content_hash(sha) and head.content_sha256 == sha


def attach_signals(
    servings: Sequence[Serving], heads: Mapping[Key, Sequence[Head]], signals: Iterable[Signal]
) -> dict[int, str]:
    """The outcome of each serving that has one, by its index. A report names a memory,
    not one of its servings, so a key's strongest report counts once: on the last serving
    before it was made, else on the first."""
    key_of = {(ns, h.memory_id): (ns, key) for (ns, key), hs in heads.items() for h in hs}
    strongest: dict[Key, Signal] = {}
    for signal in signals:
        key = key_of.get((signal.namespace, signal.memory_id))
        if key is None:
            continue
        held = strongest.get(key)
        if held is None or _strength(signal) > _strength(held):
            strongest[key] = signal
    places: dict[Key, list[int]] = {}
    for i, serving in enumerate(servings):
        places.setdefault(serving.key, []).append(i)
    marked = {}
    for key, signal in strongest.items():
        if at := places.get(key):
            before = [i for i in at if servings[i].served_at <= signal.at]
            marked[before[-1] if before else at[0]] = signal.outcome
    return marked


def _strength(signal: Signal) -> tuple[int, datetime]:
    return -OUTCOMES.index(signal.outcome), signal.at


def served_now(
    servings: Sequence[Serving], heads: Mapping[Key, Sequence[Head]], signals: Iterable[Signal]
) -> list[ServedNow]:
    """Each of `servings`, which are in time order, with what became of it."""
    outcomes = attach_signals(servings, heads, signals)
    shown = []
    for i, serving in enumerate(servings):
        held = heads.get(serving.key, ())
        head = head_of(serving, held)
        shown.append(
            ServedNow(
                serving=serving,
                since=since_of(serving, held),
                pinned=head is not None and head.pinned,
                verified=head is not None and head.verified,
                outcome=outcomes.get(i, ""),
            )
        )
    return shown
