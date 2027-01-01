"""What a refused agent asks a person to change on a pinned or protected memory: the
identity of an asked change, when it is open, and when the memory itself settled it. Pure:
the rows are read and written by `server/memory/store/change_requests.py`."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final, Literal, NamedTuple

from server.core.hashing import canonical_json, sha256_text, valid_unicode
from server.core.naming import named
from server.memory.domain import protection
from server.memory.domain.proposal_review import row_field
from server.memory.domain.temporal_sql import LIVE_STATUSES, SERVED_STATUSES
from server.memory.domain.trust import row_content_sha256

TABLE: Final = "loom.memory_change_requests"
# The migration that creates the table. No row is written, and no refusal offers a
# request, until every live replica runs it: an older one's erasure has no step for it.
CHANGE_REQUESTS_MIGRATION: Final = 375
# The migration that adds the label of what an asker read (`AskLabel`). No labelled ask is
# written until every live replica runs it: an older one lists every ask to the memory's
# readers and accepts it under the person's label alone.
LABEL_MIGRATION: Final = 558

# not a setting: the open changes of a namespace one caller is shown, past which its new one
# is refused: a bound on the queue of what it reads (its label sets, user and session)
MAX_OPEN: Final = 200
# not a setting: the wire contract's bound of a reason, in characters
MAX_REASON: Final = 1_000
# not a setting: the longest text, in characters, a refusal repeats in its `next`
MAX_NEXT_VALUE: Final = 16_000
# not a setting: the suggestions one card lists, newest first
CARD_SUGGESTIONS: Final = 20
# not a setting: the cards one read of the list or the worklist holds, newest first; past it
# the answer says more wait (`truncated`)
LISTED_MAX: Final = 1_000
# not a setting: the hex digits that tell one asker and session from another
_REQUESTER_HEX: Final = 32
# not a setting: the asks of one change a caller's read scope holds, past which a new
# session's or run's ask is filed as its principal's ask that names neither (`requester`),
# which replaces that one: a change's rows are bounded by the principals that ask it, and
# not by the calls they make.
MAX_ASKS: Final = 1_000
# The `requester` of the decision row.
DECISION: Final = ""
# The refusal of an accept of an ask a build that records no label filed.
UNRECORDED_TEXT: Final = (
    "This change was asked before Loom recorded what the asking agent had read, so its "
    "text may hold what this memory's readers may not read, and it is not accepted. "
    "Reject it, and ask the agent to suggest the change again."
)

State = Literal["open", "accepted", "rejected", "closed"]

# The changes that only show against the version the asker read.
NEEDS_BASE: Final = frozenset({"lower", "expire", "retire"})

_WHITESPACE: Final = re.compile(r"\s+")

# The change in the words a list shows.
LABELS: Final[Mapping[str, str]] = {
    "text": "change the text",
    "delete": "delete it",
    "retire": "retire it",
    "move": "move it",
    "unpin": "unpin it",
    "unverify": "remove the verification",
    "lower": "lower its confidence",
    "reject": "reject it",
    "expire": "expire it sooner",
}


def encodes(value: Any) -> bool:
    """Whether a new text can be answered: JSON carries half of a surrogate pair, and UTF-8,
    which a refusal and the list are written in, does not."""
    return valid_unicode(json.dumps(value, ensure_ascii=False))


def fingerprint(action: str, value: Any = None) -> str:
    """The identity of an asked change of one memory: its action and, for a new text, the
    text with its spacing and Unicode form normalized."""
    return sha256_text(f"{action}\0{_normalized(value) if action == 'text' else ''}")


def _normalized(value: Any) -> str:
    text = value if isinstance(value, str) else canonical_json(value)
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFC", text)).strip()


def requester(actor: str, session_id: str = "", run_id: str = "") -> str:
    """Who asks and in which session or run, hashed: a session or run that asks again
    replaces its own row, and so does a principal's ask that names neither, which is one
    asker, the principal's own."""
    within = named(session_id) or named(run_id) or ""
    return sha256_text(f"{actor}\0{within}")[:_REQUESTER_HEX]


def is_open(last_asked: datetime | None, decision: str, decided_at: datetime | None) -> bool:
    """Whether an asked change waits for a person: it was asked, and nobody decided it since.
    A rejected one stays decided, however often it is asked again."""
    if last_asked is None or decision == "rejected":
        return False
    return not decision or decided_at is None or last_asked > decided_at


def is_settled(action: str, value_sha256: str, head: Any, base: Any) -> bool:
    """Whether the memory's own state settled the change: it is gone, it holds the
    suggested text (`value_sha256`), or what was asked happened. `base` is the version the
    asker read, None when it is no longer stored: a change that only shows against it is
    then never read as made."""
    if (
        head is None
        or row_field(head, "tombstoned_at") is not None
        or row_field(head, "status") not in LIVE_STATUSES
        or protection.expired(head)
    ):
        return True
    if action == "text":
        return bool(value_sha256) and row_content_sha256(head) == value_sha256
    if action == "unpin":
        return not row_field(head, "pinned")
    if action == "unverify":
        return not protection.person_verified(head)
    if action == "retire" and row_field(head, "status") not in SERVED_STATUSES:
        return True
    if base is None:
        return False
    if action == "lower":
        return protection.confidence_lowered(head, base)
    if action == "expire":
        return protection.ends_sooner(head, base)
    if action == "retire":
        return protection.set_aside(head) and not protection.set_aside(base)
    return False  # `delete`, `move` and `reject` end the head at its key


@dataclass(frozen=True)
class History:
    """What was asked and decided about one change of one memory."""

    # The agent of each session that asked.
    askers: Mapping[str, str]
    open: bool
    # The decision row's state; "" when nobody decided.
    state: str
    decided_at: datetime | None

    @property
    def rejected_on(self) -> date | None:
        if self.state != "rejected" or self.decided_at is None:
            return None
        return self.decided_at.date()

    @classmethod
    def of(cls, rows: Sequence[Mapping[str, Any]]) -> History:
        """The change whose requests and decision are `rows`."""
        asks = [r for r in rows if r["requester"] != DECISION]
        decision = next((r for r in rows if r["requester"] == DECISION), None)
        state = str(decision["state"]) if decision else ""
        decided_at = decision["decided_at"] if decision else None
        last = max((r["asked_at"] for r in asks), default=None)
        return cls(
            askers={str(r["requester"]): str(r["asked_agent"]) for r in asks},
            open=is_open(last, state, decided_at),
            state=state,
            decided_at=decided_at,
        )


@dataclass(frozen=True, order=True)
class AskLabel:
    """The label of what an asker read: the label columns of the row its own revision of
    the memory would store (`write.revision_label`), as `loom.memory` stores them, and
    whether the asking build recorded one (`recorded`; an older build records none)."""

    input_namespaces: tuple[str, ...] = ()
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()
    recorded: bool = True

    @property
    def columns(self) -> dict[str, Any]:
        """The label columns, as a row of the label carries them."""
        return {
            "input_namespaces": list(self.input_namespaces),
            "label_set_id": self.label_set_id,
            "reach_removed": list(self.reach_removed),
        }

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> AskLabel:
        """The label an ask's row carries (its label columns and `label_recorded`)."""
        return cls(
            tuple(str(e) for e in row["input_namespaces"] or ()),
            int(row["label_set_id"] or 0),
            tuple(str(e) for e in row["reach_removed"] or ()),
            bool(row["label_recorded"]),
        )


class Asked(NamedTuple):
    """The last ask of a change: its text (JSON, '' for a change of no text), its reason
    and its label."""

    text: str
    reason: str
    label: AskLabel


NOT_ASKED: Final = Asked("", "", AskLabel(recorded=False))


class Place(NamedTuple):
    """Where the read that judged a change placed it in the order of the open ones, the
    last asked first, which a read of the next ones reads below."""

    last_asked: datetime
    memory_id: str
    fingerprint: str


@dataclass(frozen=True)
class Group:
    """One asked change of one memory, every ask of it counted: a row of the open page. It
    holds no text (`value_sha256` stands for it)."""

    memory_id: str
    memory_key: str
    fingerprint: str
    action: str
    value_sha256: str
    base_version: int
    base_sha256: str
    # The memory's own identity, which the decision row carries for its erasure.
    agent: str
    user_id: str
    session_id: str
    asked_by: str
    asked_agent: str
    asked: int
    agents: int
    last_asked: datetime
    last_version: int
    # Its place when it was judged open, which a change asked again after that statement
    # keeps, so a read of the next ones below it reads none of this read's again.
    place: Place
    # The label of each ask that names a namespace, a removal or an item, once each: a
    # reader is shown the change only when it is served every one.
    labels: tuple[AskLabel, ...] = ()


@dataclass(frozen=True)
class Card:
    """The open changes of one memory, newest first."""

    head: Any = field(repr=False)
    groups: tuple[Group, ...]

    @property
    def last_asked(self) -> datetime:
        return self.groups[0].last_asked


def cards(groups: Sequence[Group], heads: Mapping[str, Any]) -> list[Card]:
    """One card a memory of `heads`, the one asked about last first."""
    by_memory: dict[str, list[Group]] = {}
    for group in groups:
        if group.memory_id in heads:
            by_memory.setdefault(group.memory_id, []).append(group)
    made = [
        Card(
            heads[mid],
            tuple(sorted(held, key=lambda g: (g.last_asked, g.fingerprint), reverse=True)),
        )
        for mid, held in by_memory.items()
    ]
    return sorted(made, key=lambda c: (c.last_asked, c.groups[0].memory_id), reverse=True)


def moved_since(group: Group, head: Any) -> bool:
    """Whether the memory's text changed after the version the last asker read."""
    return (
        int(row_field(head, "version") or 0) > group.base_version
        and row_content_sha256(head) != group.base_sha256
    )
