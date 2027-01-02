"""What the walks over the keys of every namespace share: the cursor a pass leaves on
`loom.worker_status`, the place a process keeps beside it, the store's clock, an org's
standing in a move between cells, and the one repeat of a step the store could not
answer.

A walk reads the namespaces that hold its rows in order, and in each, pages of keys. Its
cursor names the org, the namespace and the agent it reached, never a user, a session or
a memory key: a status row names no person and no memory key. The process keeps the key
it reached (`Place`) and goes on from it while the stored cursor is the one it left; a
process that resumes from the stored cursor reads that agent's keys again.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final, Self

from server.core import ch_errors, org_move, org_registry, pg
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.memory.domain.redaction_lineage import OperandKey
from server.memory.store import entity_repair, records_copy
from server.workers import pass_context

log = logging.getLogger(__name__)

# The cursor of no walk. A status row keeps a cursor only when it is not empty.
NO_WALK: Final = "{}"
# Where a namespace's keys start: no version has an empty key.
FIRST_KEY: Final[OperandKey] = ("", "", "", "")
# What a pass answers for `waiting` at a shut cell gate, and at an org whose move between
# cells has not ended.
GATE_SHUT: Final = "cell_gate"
MOVING: Final = "the org the walk reached is moving between cells"
# An org's standing for a walk when it is not `MOVING` (`standing`).
HERE: Final = "here"
AWAY: Final = "away"


@dataclass(frozen=True)
class Cursor:
    """Where a walk stands. `since` is the store's clock in epoch milliseconds, read
    before the walk began. `after` is empty before the first namespace, (org, namespace)
    once every key of that namespace is read, and (org, namespace, agent, user_id,
    session_id, memory_key) inside the namespace, past that key. `passed`: every
    namespace is read, and `after` is empty again. A walk that keeps more than these
    stores it through `more` and reads it back through `read_more`."""

    since: int
    after: tuple[str, ...] = ()
    passed: bool = False

    @classmethod
    def parse(cls, text: str) -> Self | None:
        """The cursor a status row stores, which inside a namespace stands before the
        first key of the agent it names; None for none, for `NO_WALK` and for a text
        that is not one, each of which starts the walk again."""
        try:
            stored = json.loads(text or NO_WALK)
            after = tuple(str(part) for part in stored["after"])
            if len(after) not in (0, 2, 3):
                return None
            if len(after) == 3:
                after = (*after, "", "", "")
            more = cls.read_more(stored)
            return cls(int(stored["since"]), after, stored["passed"] is True, **more)
        except (ValueError, TypeError, KeyError):
            return None

    @classmethod
    def read_more(cls, stored: dict[str, Any]) -> dict[str, Any]:
        """The fields of a stored cursor beyond the three every walk keeps; a field that
        is missing or malformed raises, and the text is then no cursor."""
        return {}

    def more(self) -> dict[str, Any]:
        """Those fields as the status row stores them."""
        return {}

    def text(self) -> str:
        """The cursor as the status row stores it. Inside a namespace it names the agent
        and no more of the key: a status row names no user, session or memory key. One
        too long to keep (`pass_context.MAX_CURSOR`) is written at the start
        of its namespace. A pass that resumes from the text reads that agent's keys, or
        that namespace's, again."""
        text = self._text(self.after[:3])
        if len(text) > pass_context.MAX_CURSOR:
            text = self._text((*self.after[:2], ""))
        return text

    def _text(self, after: tuple[str, ...]) -> str:
        stored = {"since": self.since, "after": list(after), "passed": self.passed}
        stored |= self.more()
        return json.dumps(stored, ensure_ascii=False, separators=(",", ":"))

    def place(self) -> tuple[str, str]:
        """The (org, namespace) the walk reached, two empty strings before the first."""
        return (self.after[0], self.after[1]) if self.after else ("", "")

    def key(self) -> OperandKey:
        """Inside a namespace, the key the walk is past."""
        agent, user_id, session_id, memory_key = self.after[2:]
        return (agent, user_id, session_id, memory_key)


class Place[C: Cursor]:
    """The cursor one walk's process left last, with the key it reached: the stored text
    names no key, so a pass goes on from this one while the stored cursor is its text."""

    def __init__(self, kind: type[C]) -> None:
        self.kind = kind
        self.reached: C | None = None

    def resumed(self) -> C | None:
        """The cursor the pass goes on from: this process's own while the stored cursor
        is the text it left, else the stored one."""
        text = pass_context.resume_cursor()
        if self.reached is not None and self.reached.text() == text:
            return self.reached
        return self.kind.parse(text)

    def leave(self, cursor: C) -> C:
        """Leave `cursor` for the next pass and keep it as the place this process
        reached."""
        self.reached = cursor
        pass_context.set_cursor(cursor.text())
        return cursor


async def clock_ms() -> int:
    """The present in epoch milliseconds on the clock the beats of the processes are
    judged on (`instances.read_below`): Postgres's under its authority, else
    ClickHouse's."""
    if pg.enabled():
        return int((await records_copy.clock()).timestamp() * 1000)
    return await entity_repair.clock_ns(get_client()) // 1_000_000


def gate_shut() -> bool:
    """Whether the cell gate is shut: a walk then ends its pass with the cursor where it
    is."""
    return org_registry.gate_shut()


def standing(org: str) -> str:
    """Where a move between cells leaves `org` for a walk: `HERE` with no move, or with
    one under which this cell still serves and changes its rows; `MOVING` while a move
    lists it `moving`, `sealed` or `incoming`, which ends with the org held here, whose
    keys the walk then reads, or moved away; `AWAY` once it moved away, when this cell no
    longer serves or changes its rows and a walk passes its namespaces by: a mutation of
    them is refused (`org_registry.check_mutation`)."""
    listed = org_registry.listing(org)
    state = org_move.HELD if listed is None else listed.state
    if state in org_move.FENCES_ANY:
        return MOVING
    return AWAY if state in org_move.REFUSES_WORK else HERE


async def once_more[T](
    step: Callable[..., Awaitable[T]], *args: Any, room_s: float, walk: str
) -> T:
    """`step(*args)`, a read or a whole page with its writes, sent once more after a
    failure a retry may pass (`ch_errors.retry_may_pass`) while the pass has more than
    `room_s` seconds left, what the walk named `walk` starts a page with. A page sent
    again counts what is left and writes no more than that."""
    try:
        return await step(*args)
    except Exception as e:  # raised again unless a retry may pass it
        if not ch_errors.retry_may_pass(e) or pass_context.time_left() <= room_s:
            raise
        log.warning("%s: a step failed, sent once more: %s", walk, error_summary(e))
    return await step(*args)
