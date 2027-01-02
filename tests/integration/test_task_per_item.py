"""Task outcomes and run board lines drawn from per-item reads, in this process over HTTP on
a server that requires a token (`per_item_writes`): x read the copy `P`, whose list names x
and l, and writes into `eng`, which r reads too.

x's note on a task, its failure and refusal reasons, its run board line, its checks' texts
and its run's final response, sent with no outcome, are kept for x: x reads their text, l
reads the placeholder.
x's outcome sent `labelled` is stored for the readers `P`'s list admits: l gets, lists and
counts the task; r, the bot b and an admin of every namespace, whom the list does not name,
do none of these, nor does l once taken off the list; and the answer counts the one reader
it leaves out. x's run board line sent `labelled` reads as '' to r and b. A webhook notice,
whose receiver no check runs for, leaves out every event of the task whose outcome is
labelled; a reader's cursor read serves them to l and none of them to r, not even the
claim, which carries no line, and reads on past them, and so does the inbox's `task.watch`
stream, which frames l's without the line's texts. Every op that stores a line has a case.
"""

from __future__ import annotations

import functools
import importlib
import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from server.auth.bearer import verify_bearer_header
from server.auth.context import set_current_auth
from server.core import per_item_scope, request_work
from server.core.label_scope import KEPT_PRIVATE_TEXT
from server.identity.app.per_item_facts import request_facts
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.domain.access_list import AccessList
from server.operations.registry import ALL_OPERATIONS
from server.tasks.app import per_item as lines
from server.tasks.app import watch_routes
from server.tasks.domain import cursors as task_cursors
from server.tasks.store import repo
from server.tasks.store.rows import EventPage
from tests.integration import _mirrored_copy
from tests.integration.per_item_questions import (  # noqa: F401 — fixture reuse
    Asking,
    asking,
)
from tests.integration.per_item_world import email
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    Writes,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

INBOX = "eng-work"
RUN = "x-price-review"
NOTE = "The list price rises four percent next quarter."


@dataclass
class Board:
    """x's inbox in `eng`, after x read `P`."""

    writes: Writes

    async def call(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`op` in `eng` with the token of `who` (`xw` for x's writer token)."""
        w = self.writes.w
        sent = {"Authorization": f"Bearer {w.tokens[who]}"}
        r = await w.http.post(
            f"/v1/{op}", json={"org": w.org, "namespace": ENG, **body}, headers=sent
        )
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def task(self) -> tuple[str, int]:
        """A task of the inbox x posted and claimed, and the claim's fence."""
        created = await self.call(
            "xw",
            "task.create",
            {"agent": AGENT, "inbox": INBOX, "kind": "review", "title": "Review the prices"},
        )
        task_id = str(created["task"]["task_id"])
        if created["task"]["status"] == "triage":
            await self.call("admin", "task.accept", {"agent": "ops", "task_id": task_id})
        claimed = await self.call("xw", "task.claim", {"agent": AGENT, "task_id": task_id})
        return task_id, int(claimed["task"]["fence"])

    async def get(self, who: str, task_id: str) -> dict[str, Any]:
        return await self.call(who, "task.get", {"agent": AGENT, "task_id": task_id})

    async def sees(self, who: str, task_id: str) -> tuple[bool, int]:
        """Whether `who` gets and lists the done task, and the done tasks it counts."""
        got = await self.get(who, task_id)
        listed = await self.call(
            who, "task.list", {"agent": AGENT, "inbox": INBOX, "statuses": ["done"]}
        )
        ids = {str(t["task_id"]) for t in listed["tasks"]}
        assert got["found"] is (task_id in ids), (who, got, ids)
        counts = await self.call(who, "task.counts", {"agent": AGENT, "inbox": INBOX})
        return got["found"], sum(int(c["n"]) for c in counts["counts"] if c["status"] == "done")

    async def notes(self, who: str, task_id: str) -> list[str]:
        out = await self.call(who, "task.history", {"agent": AGENT, "task_id": task_id})
        return [str(e["note"]) for e in out["events"] if e["event"] == "progress"]


@pytest_asyncio.fixture
async def board(writes: Writes) -> Board:  # noqa: F811
    b = Board(writes)
    await b.call(
        "admin",
        "inbox.register",
        {
            "agent": "ops",
            "inbox": INBOX,
            "owner_agent": AGENT,
            "accept_disclosure": ["confidential", "internal", "public_ok"],
        },
    )
    await writes.read(writes.w.item_p)
    return b


def _kept(answer: dict[str, Any]) -> None:
    held = answer["withheld"]
    assert held is not None and held["reason"] == "derived_from_mirror", answer
    assert held["kept_in"]["namespace"] == ENG


async def test_a_note_sent_with_no_outcome_is_kept_for_its_person(board: Board) -> None:
    task_id, fence = await board.task()
    body = {"agent": AGENT, "task_id": task_id, "fence": fence, "note": NOTE}
    _kept(await board.call("xw", "task.progress", body))
    assert await board.notes("xw", task_id) == [NOTE]
    assert await board.notes("l", task_id) == [KEPT_PRIVATE_TEXT]


async def test_a_labelled_outcome_reaches_only_the_readers_its_items_admit(
    board: Board,
) -> None:
    task_id, fence = await board.task()
    out = await board.call(
        "xw",
        "task.complete",
        {
            "agent": AGENT,
            "task_id": task_id,
            "fence": fence,
            "outcome": {"summary": NOTE},
            "per_item_outcome": "labelled",
        },
    )
    # r reads `eng` and `P`'s list leaves r out.
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    # The bot b and an admin of every namespace read `eng` too, and the list names neither.
    for who, admitted in (("l", True), ("r", False), ("b", False), ("admin", False)):
        assert await board.sees(who, task_id) == (admitted, int(admitted)), who
    assert (await board.get("l", task_id))["task"]["outcome"] == {"summary": NOTE}
    # l taken off the list neither gets, lists nor counts it from then on.
    await _mirrored_copy.set_access(board.writes.w.p, AccessList(emails=(email("x"),)))
    assert await board.sees("l", task_id) == (False, 0)


async def test_a_failure_and_a_refusal_reason_are_kept_for_their_person(board: Board) -> None:
    failed, fence = await board.task()
    partial = {"summary": NOTE}
    body = {"agent": AGENT, "task_id": failed, "fence": fence, "reason": NOTE, "outcome": partial}
    _kept(await board.call("xw", "task.fail", body))
    refused, _ = await board.task()
    body = {"agent": AGENT, "task_id": refused, "reason": NOTE}
    _kept(await board.call("xw", "task.wont_do", body))
    # The failure's partial outcome reads as the placeholder; the refusal stored none, and a
    # field with no text stays empty.
    for task_id, outcome, placeholder in (
        (failed, partial, {"text": KEPT_PRIVATE_TEXT}),
        (refused, {}, {}),
    ):
        mine = (await board.get("xw", task_id))["task"]
        assert (mine["reason"], mine["outcome"]) == (NOTE, outcome)
        theirs = (await board.get("l", task_id))["task"]
        assert (theirs["reason"], theirs["outcome"]) == (KEPT_PRIVATE_TEXT, placeholder)


async def test_a_run_board_line_and_a_final_response_are_kept_for_their_person(
    board: Board,
) -> None:
    await board.call("xw", "run.begin", {"agent": AGENT, "run_id": RUN, "goal": "Review prices"})
    grep = {"check_id": "c1", "name": "grep", "result": "pass", "command": "grep -r price"}
    report = {"run_id": RUN, "doing": NOTE, "checks": [{**grep, "summary": NOTE}]}
    _kept(await board.call("xw", "run.progress", report))
    mine = await board.call("xw", "run.get", {"run_id": RUN})
    theirs = await board.call("l", "run.get", {"run_id": RUN})
    assert (mine["state"]["doing"], theirs["state"]["doing"]) == (NOTE, KEPT_PRIVATE_TEXT)
    # A check's command and summary are kept with the report's line.
    assert [(c["command"], c["summary"]) for c in mine["check_runs"]] == [("grep -r price", NOTE)]
    assert [(c["command"], c["summary"]) for c in theirs["check_runs"]] == [
        (KEPT_PRIVATE_TEXT, KEPT_PRIVATE_TEXT)
    ]
    closed = await board.call(
        "xw", "run.complete", {"run_id": RUN, "status": "completed", "final_response": NOTE}
    )
    _kept(closed)
    mine = await board.call("xw", "run.get", {"run_id": RUN})
    theirs = await board.call("l", "run.get", {"run_id": RUN})
    assert mine["run"]["final_response"] == NOTE
    assert theirs["run"]["final_response"] == KEPT_PRIVATE_TEXT


async def test_a_labelled_run_board_line_reads_only_for_the_readers_its_items_admit(
    board: Board,
) -> None:
    await board.call("xw", "run.begin", {"agent": AGENT, "run_id": RUN, "goal": "Review prices"})
    body = {"run_id": RUN, "doing": NOTE, "per_item_outcome": "labelled"}
    out = await board.call("xw", "run.progress", body)
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    for who, doing in (("xw", NOTE), ("l", NOTE), ("r", ""), ("b", "")):
        got = await board.call(who, "run.get", {"run_id": RUN})
        assert got["state"]["doing"] == doing, who


async def test_a_labelled_task_reaches_no_notice_and_a_cursor_reads_past_its_events(
    board: Board,
) -> None:
    w = board.writes.w
    kept_id, kept_fence = await board.task()
    kept = {"agent": AGENT, "task_id": kept_id, "fence": kept_fence}
    await board.call("xw", "task.progress", {**kept, "note": NOTE})
    task_id, fence = await board.task()
    owned = {"agent": AGENT, "task_id": task_id, "fence": fence}
    await board.call(
        "xw", "task.complete", {**owned, "outcome": {"n": 1}, "per_item_outcome": "labelled"}
    )

    async def read(keep: Any) -> tuple[dict[str, set[str]], EventPage]:
        """The events `keep` serves, by task, and the page."""
        page = await repo.events_since(
            w.org, since_seq=0, lag_s=0, warning_scope=WHOLE_NAMESPACE, inbox=INBOX, keep=keep
        )
        events: dict[str, set[str]] = {}
        for e in page.events:
            events.setdefault(str(e["task_id"]), set()).add(str(e["event"]))
        return events, page

    # A webhook's receiver: no check runs for it, so no event of the task whose outcome is
    # labelled reaches it, not even its claim; the kept note's event does, with no text in a
    # notice.
    notice, notice_to = await read(functools.partial(lines.unlabelled, w.org))
    assert task_id not in notice and "progress" in notice[kept_id]
    pages: dict[str, tuple[dict[str, set[str]], EventPage]] = {}
    try:
        for who in ("l", "r"):
            auth = await verify_bearer_header(f"Bearer {w.tokens[who]}")
            set_current_auth(auth)
            # The per-item scope the op endpoint resolves for a `task.updates` call, in
            # place of the one this process's earlier calls left bound, and a request's
            # own work: the check of a labelled line's items marks it, and admits none
            # where there is none to mark.
            facts = request_facts("task.updates", auth, transport="http")
            scope = per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)
            per_item_scope.clear()
            with per_item_scope.bound(scope), request_work.bind(request_work.RequestWork()):
                pages[who] = await read(functools.partial(lines.events_served, w.org))
    finally:
        set_current_auth(None)
    # The filter of a `task.updates` cursor read, in a request's own work as the op runs it:
    # l, whom the outcome's items admit, is served the task's events; r none of them, not
    # even the claim, which carries no line, since r's reads answer the task as missing. A
    # `task.watch` stream runs the same filter in its route, which the watch case reads.
    assert {"claimed", "done"} <= pages["l"][0][task_id]
    assert task_id not in pages["r"][0] and "progress" in pages["r"][0][kept_id]
    # Each cursor reads on past the events its reader is not served, to its bound, which it
    # answers: no position it answers is the seq of an event it dropped.
    for page in (notice_to, pages["r"][1], pages["l"][1]):
        assert not page.more and page.shown == page.read_to > 0


async def _watched(board: Board, who: str) -> dict[str, dict[str, dict[str, Any]]]:
    """The frames `who`'s watch of the inbox streams in one second: by task, each event's
    by its name."""
    w = board.writes.w
    app = FastAPI()
    watch_routes.attach(app)
    # A request reaches the route with no per-item scope and no work bound; those this
    # process's earlier calls bound stay in the test's context.
    per_item_scope.clear()
    with request_work.bind(None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            r = await c.get(
                "/v1/task/watch",
                params={"org": w.org, "inbox": INBOX, "max_seconds": 1, "heartbeat_seconds": 1},
                headers={"Authorization": f"Bearer {w.tokens[who]}"},
            )
    assert r.status_code == 200, r.text[:400]
    frames: dict[str, dict[str, dict[str, Any]]] = {}
    for line in r.text.splitlines():
        if line.startswith("data: {"):
            event = json.loads(line.removeprefix("data: "))
            frames.setdefault(str(event["task_id"]), {})[str(event["event"])] = event
    return frames


async def test_a_watch_streams_a_labelled_tasks_events_to_the_readers_its_items_admit(
    board: Board,
    asking: Asking,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """l and r watch the inbox as writers of `eng`, which a watch of an inbox asks."""
    kept_id, kept_fence = await board.task()
    kept = {"agent": AGENT, "task_id": kept_id, "fence": kept_fence}
    await board.call("xw", "task.progress", {**kept, "note": NOTE})
    task_id, fence = await board.task()
    owned = {"agent": AGENT, "task_id": task_id, "fence": fence}
    done = {**owned, "outcome": {"summary": NOTE}, "per_item_outcome": "labelled"}
    await board.call("xw", "task.complete", done)
    # The watch reads the events past the cursor's lag.
    monkeypatch.setattr(task_cursors, "LAG_SECONDS", 0)
    streamed = {who: await _watched(board, who) for who in ("lw", "rw")}
    # l, whom the outcome's items admit, is woken by the task's events, the labelled line's
    # framed without its texts: the stream records no read.
    assert {"claimed", "done"} <= streamed["lw"].get(task_id, {}).keys(), streamed["lw"]
    framed = streamed["lw"][task_id]["done"]
    assert (framed["reason"], framed["note"], framed["patch"]) == ("", "", {}), framed
    # r is woken by none of them, not even the claim, and by the kept note's event.
    assert task_id not in streamed["rw"] and "progress" in streamed["rw"][kept_id]


# Every op that stores a line -> the case that writes one through it.
LINE_CASES: dict[str, str] = {
    "task.progress": "test_a_note_sent_with_no_outcome_is_kept_for_its_person",
    "task.complete": "test_a_labelled_outcome_reaches_only_the_readers_its_items_admit",
    "task.fail": "test_a_failure_and_a_refusal_reason_are_kept_for_their_person",
    "task.wont_do": "test_a_failure_and_a_refusal_reason_are_kept_for_their_person",
    "run.progress": "test_a_run_board_line_and_a_final_response_are_kept_for_their_person",
    "run.complete": "test_a_run_board_line_and_a_final_response_are_kept_for_their_person",
    # A declared summary needs a repository the code index holds.
    "run.intent": "tests/unit/test_run_intent.py::"
    "test_a_declared_summary_is_stored_with_its_line_on_every_row",
    # A question and its answer are written in the question world.
    "question.ask": "tests/integration/test_questions_per_item.py::"
    "test_a_question_a_reader_is_left_out_of_is_kept_for_its_person",
    "question.answer": "tests/integration/test_questions_per_item.py::"
    "test_an_answer_whose_items_its_question_does_not_carry_reads_as_answered_privately",
}


def test_every_op_that_stores_a_line_has_a_case() -> None:
    assert {op.name for op in ALL_OPERATIONS if op.stores_lines} == set(LINE_CASES)
    for case in LINE_CASES.values():
        # A case in another module is named by its node id, `path::name`.
        path, _, name = case.rpartition("::")
        module = path.removesuffix(".py").replace("/", ".")
        where = vars(importlib.import_module(module)) if path else globals()
        assert callable(where.get(name)), case
