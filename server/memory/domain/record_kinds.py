"""The kinds of development knowledge, declared once: requirement, hypothesis, experiment
and decision. A row of a kind is a memory row whose `memory_type` is the kind; its status
and whether it was set aside are server-owned tags on the row (`kind-status:`,
`set-aside:` and their companions), so a read that holds the row's tags holds its state.

A leaf: it imports `memory_types`, `decision_schema` and the standard library only.
`state_of` reads a row's state; `state_value` and `cause_value` are the Python twins of
`state_sql` and `cause_sql`, which a statement selects to read the same over stored rows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, get_args

from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.memory_types import KIND_TYPES

Kind = Literal["requirement", "hypothesis", "experiment", "decision"]
SetAsideReason = Literal["priority", "constraint", "scope", "premise", "other"]
# What keeps a row from being pursued: refuted wins over set aside.
Pursuit = Literal["refuted", "set_aside", ""]

# The reserved tag prefixes; the value follows the colon.
STATUS: Final = "kind-status:"
STATUS_BY: Final = "kind-status-by:"
STATUS_ON: Final = "kind-status-on:"
SET_ASIDE: Final = "set-aside:"
SET_ASIDE_ON: Final = "set-aside-on:"
SET_ASIDE_NOTE: Final = "set-aside-note:"

# Each reason by its tag value; any other value reads `other`.
_REASONS: Final[Mapping[str, SetAsideReason]] = {r: r for r in get_args(SetAsideReason)}


@dataclass(frozen=True, slots=True)
class KindSpec:
    kind: Kind
    # The memory_schemas name of the kind's records; the kind's own name for all four.
    schema: str
    # The prefix a record op's key takes from the name; "" for a decision (`decision_key`).
    key_prefix: str
    statuses: tuple[str, ...]
    # The status a row with no status tag reads. An untagged experiment reads `done`: a
    # row written as one before any run state reports a result.
    default_status: str


KINDS: Final[Mapping[str, KindSpec]] = {
    spec.kind: spec
    for spec in (
        KindSpec("requirement", "requirement", "req:", (), ""),
        KindSpec("hypothesis", "hypothesis", "hyp:", ("open", "supported", "refuted"), "open"),
        KindSpec("experiment", "experiment", "exp:", ("planned", "done"), "done"),
        KindSpec("decision", "decision", "", ("proposed", "decided"), "decided"),
    )
}
# The kinds whose status only `kind_state` serves; a decision's stage is served as `stage`.
NON_DECISION_KINDS: Final = KIND_TYPES - {"decision"}


@dataclass(frozen=True, slots=True)
class SetAsideFacts:
    reason: SetAsideReason
    note: str
    on: str  # YYYY-MM-DD, UTC


@dataclass(frozen=True, slots=True)
class State:
    kind: Kind
    status: str
    status_by: str = ""
    status_on: str = ""
    set_aside: SetAsideFacts | None = None


@dataclass(frozen=True, slots=True)
class KindHead:
    """One row at a key, as `store.reads.kind_heads` returns it: live and served, or one
    that holds its value when read with `held`."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str
    memory_type: str
    tags: tuple[str, ...]
    actor: str
    created_at: datetime  # aware UTC
    version: int
    sensitivity: str
    text: str  # the decoded value, at most 400 characters

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.agent, self.user_id, self.session_id, self.memory_key)


def tag_value(tags: Iterable[str], prefix: str) -> str:
    """The rest of the first tag that starts with `prefix` (exact case), else ''."""
    return next((t[len(prefix) :] for t in tags if t.startswith(prefix)), "")


def state_of(memory_type: str, tags: Iterable[str]) -> State | None:
    """The state a row of `memory_type` holding `tags` reads; None when it is of no kind.
    A status tag the kind does not know reads as the kind's default, and a set-aside reason
    it does not know reads `other`, so no stored tag makes a read fail."""
    spec = KINDS.get(memory_type)
    if spec is None:
        return None
    tags = tuple(tags)
    if spec.kind == "decision":
        status = "proposed" if PROPOSED_TAG in tags else "decided"
    else:
        stated = tag_value(tags, STATUS)
        status = stated if stated in spec.statuses else spec.default_status
    aside = None
    if any(t.startswith(SET_ASIDE) for t in tags):
        aside = SetAsideFacts(
            _REASONS.get(tag_value(tags, SET_ASIDE), "other"),
            tag_value(tags, SET_ASIDE_NOTE),
            tag_value(tags, SET_ASIDE_ON),
        )
    if spec.kind != "hypothesis":
        return State(spec.kind, status, set_aside=aside)
    return State(spec.kind, status, tag_value(tags, STATUS_BY), tag_value(tags, STATUS_ON), aside)


def pursuit(state: State | None) -> Pursuit:
    """Why a row is no longer pursued: `refuted` for a refuted hypothesis, else `set_aside`
    while it is set aside, else ''."""
    if state is None:
        return ""
    if state.kind == "hypothesis" and state.status == "refuted":
        return "refuted"
    return "set_aside" if state.set_aside is not None else ""


def state_value(memory_type: str, tags: Iterable[str]) -> Pursuit:
    """The Python twin of `state_sql`."""
    return pursuit(state_of(memory_type, tags))


def cause_value(memory_type: str, tags: Iterable[str]) -> str:
    """The Python twin of `cause_sql`: what refuted a hypothesis, or a set-aside row's
    reason and note on two lines; '' for a row that is neither."""
    state = state_of(memory_type, tags)
    if state is None:
        return ""
    if pursuit(state) == "refuted":
        return state.status_by
    aside = state.set_aside
    return f"{aside.reason}\n{aside.note}" if aside is not None else ""


# The SQL twins, built from the constants above, over a row's `memory_type` and `tags`.
_KIND_LIST: Final = ", ".join(f"'{k}'" for k in sorted(KIND_TYPES))
_REASON_LIST: Final = ", ".join(f"'{r}'" for r in get_args(SetAsideReason))


def _after(prefix: str, a: str) -> str:
    """The SQL twin of `tag_value`: '' when no tag starts with `prefix`."""
    return f"substring(arrayFirst(t -> startsWith(t, '{prefix}'), {a}tags), {len(prefix) + 1})"


def _refuted(a: str) -> str:
    return f"({a}memory_type = 'hypothesis' AND {_after(STATUS, a)} = 'refuted')"


def _set_aside(a: str) -> str:
    return (
        f"({a}memory_type IN ({_KIND_LIST}) "
        f"AND arrayExists(t -> startsWith(t, '{SET_ASIDE}'), {a}tags))"
    )


def _prefix(alias: str) -> str:
    return f"{alias}." if alias else ""


def state_sql(alias: str = "") -> str:
    """`refuted`, `set_aside` or '' for a stored row, as `state_value` reads it."""
    a = _prefix(alias)
    return f"multiIf({_refuted(a)}, 'refuted', {_set_aside(a)}, 'set_aside', '')"


def cause_sql(alias: str = "") -> str:
    """A stored row's cause, as `cause_value` reads it."""
    a = _prefix(alias)
    reason = _after(SET_ASIDE, a)
    return (
        f"multiIf({_refuted(a)}, {_after(STATUS_BY, a)}, {_set_aside(a)}, "
        f"concat(if({reason} IN ({_REASON_LIST}), {reason}, 'other'), '\\n', "
        f"{_after(SET_ASIDE_NOTE, a)}), '')"
    )


def not_current_sql(alias: str = "") -> str:
    """A stored row that is refuted or set aside: `state_sql` is not ''."""
    a = _prefix(alias)
    return f"({_refuted(a)} OR {_set_aside(a)})"


NOT_CURRENT_SQL: Final = not_current_sql()
