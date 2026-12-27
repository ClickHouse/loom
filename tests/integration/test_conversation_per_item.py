"""Conversation turns drawn from per-item reads, in a thread of `eng` that x and l both read,
in this process over HTTP on a server that requires a token (`per_item_writes`): x read the
copy `P`, whose list names x and l, and writes into `eng`, which r reads too. Recording is
on, so every reader of `eng` reads every session of it.

x's turn sent with no outcome, appended, imported or saved, is kept for x: x's thread read
holds and counts it, l's and r's neither hold nor count it, and a thread that holds no
other turn is listed to x alone. x's turn sent `labelled` is stored for the readers `P`'s
list admits: x and l read and count it, r, the bot b and an admin of every namespace do
not. A turn x appended before reading `P` is everyone's, the positive control, so an empty
read cannot pass by accident. Deleting the session erases the kept turn with the rest.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio

from tests.integration.per_item_world import SHADOW
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    Writes,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

PLAIN = "The team meets on Tuesdays."
NOTE = "The list price rises four percent next quarter."


class Thread:
    """A thread of `eng` whose first turn x appended before reading `P`."""

    def __init__(self, world: Writes) -> None:
        self.writes = world
        self.id = f"t-{uuid.uuid4().hex[:10]}"

    async def call(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`op` in `eng` with the token of `who` (`xw` for x's writer token)."""
        return dict(await self.writes.w.ok(who, op, {"namespace": ENG, "agent": AGENT, **body}))

    async def say(
        self, msg_id: str, text: str, op: str = "conversation.append", **more: Any
    ) -> dict[str, Any]:
        """x's turn `msg_id` of this thread, sent by `op`; its answer."""
        turn = {"thread_id": self.id, "msg_id": msg_id, "role": "user", "content": text}
        return await self.call("xw", op, {**turn, **more})

    async def read_by(self, who: str) -> tuple[list[str], int]:
        """The turns `who`'s thread read holds, oldest first, and the count it answers."""
        got = await self.call(
            who,
            "conversation.get",
            {"agent": "*", "thread_id": self.id, "include_messages": True},
        )
        return [str(m["content"]) for m in got["messages"]], int(got["msg_count"])

    async def listed_to(self, who: str) -> dict[str, int]:
        """thread -> its count, for the threads `who` lists in `eng`."""
        out = await self.call(who, "conversation.threads", {"agent": "*"})
        return {str(t["thread_id"]): int(t["msg_count"]) for t in out["threads"]}

    async def stored(self) -> dict[str, int]:
        """namespace -> the turns of this thread it holds, `eng` and its shadow."""
        rows = await self.writes.w.store.query_all(
            "SELECT namespace, uniqExact(msg_id) AS n FROM loom.conversations"
            " WHERE org = {org:String} AND thread_id = {t:String}"
            " AND namespace IN ({ns:String}, {shadow:String})"
            " GROUP BY namespace SETTINGS select_sequential_consistency = 1",
            {"org": self.writes.w.org, "t": self.id, "ns": ENG, "shadow": SHADOW},
        )
        return {str(r["namespace"]): int(r["n"]) for r in rows}


@pytest_asyncio.fixture
async def thread(writes: Writes) -> Thread:  # noqa: F811
    t = Thread(writes)
    await writes.w.ok("admin", "conversation.set_logging", {"namespace": ENG, "enabled": True})
    await t.say("m0", PLAIN)
    await writes.read(writes.w.item_p)
    return t


def _kept(answer: dict[str, Any]) -> None:
    held = answer["withheld"]
    assert held is not None and held["reason"] == "derived_from_mirror", answer
    assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}, answer


@pytest.mark.parametrize("op", ["conversation.append", "conversation.import"])
async def test_a_turn_sent_with_no_outcome_is_kept_for_its_writer(thread: Thread, op: str) -> None:
    answer = await thread.say("m1", NOTE, op)
    assert answer["stored"] is True and answer["reason"] == "", answer
    _kept(answer)
    assert await thread.stored() == {ENG: 1, SHADOW: 1}
    assert await thread.read_by("xw") == ([PLAIN, NOTE], 2)
    for who in ("l", "r"):
        assert await thread.read_by(who) == ([PLAIN], 1), who


async def test_a_turn_sent_again_answers_a_duplicate_and_stays_kept(thread: Thread) -> None:
    _kept(await thread.say("m1", NOTE))
    again = await thread.say("m1", NOTE)
    assert (again["stored"], again["reason"], again["withheld"]) == (True, "duplicate", None)
    assert await thread.stored() == {ENG: 1, SHADOW: 1}
    assert await thread.read_by("l") == ([PLAIN], 1)


async def test_a_labelled_turn_reaches_only_the_readers_its_items_admit(thread: Thread) -> None:
    answer = await thread.say("m1", NOTE, per_item_outcome="labelled")
    # r reads `eng` and `P`'s list leaves r out.
    assert (answer["withheld"], answer["withheld_from_readers"]) == (None, 1), answer
    for who in ("xw", "l"):
        assert await thread.read_by(who) == ([PLAIN, NOTE], 2), who
    # The bot b and an admin of every namespace read `eng` too, and the list names neither.
    for who in ("r", "b", "admin"):
        assert await thread.read_by(who) == ([PLAIN], 1), who


async def test_a_saved_turn_drawn_from_a_read_is_kept_for_its_writer(thread: Thread) -> None:
    body = {"conversation_id": thread.id, "message_id": "m1", "role": "user"}
    answer = await thread.call(
        "xw", "conversation.save_message", {**body, "content": NOTE, "user_id": "x"}
    )
    _kept(answer)
    assert await thread.stored() == {ENG: 1, SHADOW: 1}
    assert await thread.read_by("xw") == ([PLAIN, NOTE], 2)
    assert await thread.read_by("l") == ([PLAIN], 1)


async def test_a_thread_of_kept_turns_alone_is_listed_to_its_writer_alone(
    thread: Thread,
    writes: Writes,  # noqa: F811
) -> None:
    alone = Thread(writes)
    _kept(await alone.say("m0", NOTE))
    assert (await thread.listed_to("xw")).get(alone.id) == 1
    for who in ("l", "r"):
        listed = await thread.listed_to(who)
        assert alone.id not in listed and listed.get(thread.id) == 1, (who, listed)


async def test_deleting_the_session_erases_its_kept_turn(thread: Thread) -> None:
    _kept(await thread.say("m1", NOTE))
    out = await thread.call(
        "admin", "conversation.delete", {"thread_id": thread.id, "confirm_thread_id": thread.id}
    )
    assert out["status"] == "completed", out
    assert await thread.stored() == {}
    assert await thread.read_by("xw") == ([], 0)
