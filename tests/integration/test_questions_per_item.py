"""Questions asked and answered after per-item reads, end to end over HTTP in this process
(`per_item_questions`): x's run asks the people of `eng`, x, l and r, after x read the
copy `P`, whose list names x and l.

A question r is left out of is kept for x: no read of l's or r's serves, lists or counts
it, their inbox watch and the inbox's webhook notice carry none of its events, and they
cannot answer it; x reads it, `loom questions` says once that it is kept, and x's answer
records no decision. Asked for `labelled`, it reaches l and not r, and l's answer stays
on it. An answer whose items the question does not carry leaves the question served to
every reader it was: a reader its items refuse, and every reader but its answerer when it
is kept, reads it as answered privately. No read of a writer the items leave out names
any text of a kept or labelled question (the cross-principal leakage case). A bot's
question is labelled, and answers the same bytes whether or not its items leave a reader
of the inbox out. Every body that asks for no `per_item_outcome` is one a client that
predates the field sends.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server.core import webhooks
from server.core.label_scope import ItemRef
from server.core.webhook_secrets import webhook_secret_org_prefix
from server.knowledge.domain.access_list import AccessList, to_json
from server.memory.app import run_reads
from server.memory.domain.run_reads import ITEM
from server.tasks.app import watch_routes
from server.tasks.domain import cursors as task_cursors
from server.tasks.workers import webhook_deliver
from tests.integration import _mirrored_copy
from tests.integration.per_item_questions import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    INBOX,
    OPTIONS,
    Asking,
    asking,
    every_read,
    no_read,
    per_item,
    served,
    writes,
)
from tests.integration.per_item_world import WRITER, email

pytestmark = pytest.mark.asyncio

QUESTION = "Do we hold the list price next quarter?"


async def _watched(at: Asking, who: str) -> set[str]:
    """The tasks whose events `who`'s watch of the inbox streams in one second."""
    app = FastAPI()
    watch_routes.attach(app)
    token = at.w.tokens[{"x": "xw", "l": "lw", "r": "rw"}[who]]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.get(
            "/v1/task/watch",
            params={"org": at.w.org, "inbox": INBOX, "max_seconds": 1, "heartbeat_seconds": 1},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text[:400]
    frames = [line.removeprefix("data: ") for line in r.text.splitlines()]
    return {json.loads(f)["task_id"] for f in frames if f.startswith("{")}


async def _noticed(at: Asking, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The tasks whose events the inbox's webhook notice carries."""
    sent = AsyncMock(return_value=webhooks.Delivery(200))
    monkeypatch.setattr(webhook_deliver.webhooks, "post", sent)
    ref = f"{webhook_secret_org_prefix(at.w.org)}QUESTIONS"
    inbox = {
        "org": at.w.org,
        "inbox": INBOX,
        "webhook_url": "https://receiver.example.com/loom",
        "webhook_secret_ref": ref,
    }
    done = await webhook_deliver._deliver_inbox(
        None,
        inbox,
        None,
        now=datetime.now(UTC),
        env={ref: "a-test-secret"},
        may_read_on=lambda: False,
    )
    assert done == "delivered", done
    body = json.loads(sent.await_args.args[3])
    return {str(e["task_id"]) for e in body["events"]}


async def test_a_question_a_reader_is_left_out_of_is_kept_for_its_person(
    asking: Asking,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = asking
    plain = await at.ask("Which supplier do we ask first?")
    await at.read("x", at.w.item_p)
    asked = await at.ask(QUESTION)
    qid = asked["question_id"]
    assert asked["status"] == "open" and asked["withheld"]["kept_in"] == {
        "namespace": ENG,
        "user_id": "x",
    }, asked
    for who in ("l", "r"):
        assert await at.served_to(who, qid) == no_read(1), who
        r = await at.answer(who, qid)
        assert r.status_code == 404, (who, r.text[:300])
    assert await at.served_to("x", qid) == every_read(2)
    assert (await at.served_to("r", plain["question_id"]))["list"]
    # The watch and the notice read the events past the cursor's lag.
    monkeypatch.setattr(task_cursors, "LAG_SECONDS", 0)
    assert await _watched(at, "r") == {plain["question_id"]}
    assert await _watched(at, "x") == {plain["question_id"], qid}
    assert await _noticed(at, monkeypatch) == {plain["question_id"]}

    from loom import cli_questions
    from loom.questions import view_of

    task = await at.task("x", qid)
    assert task is not None and task["kept_for_you"] is True
    shown = cli_questions.render_question(
        view_of(task), precedents=[], for_me=True, run_ended=False, by_agent=False, repeated=()
    )
    assert shown.count(cli_questions.TEXT["question_kept"]) == 1

    out = await at.answer("x", qid, note="The quarter is booked.")
    assert out.status_code == 200, out.text[:400]
    given = out.json()["answer"]
    assert (given["label"], given["decision_key"]) == ("Hold the list price", ""), given
    polled = (await at.poll("x", qid)).json()
    assert polled["status"] == "answered" and polled["answer"]["note"] == "The quarter is booked."
    assert not (await at.served_to("r", qid))["get"]


async def test_a_labelled_question_reaches_the_readers_its_items_admit(
    asking: Asking,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    at = asking
    await at.read("x", at.w.item_p)
    asked = await at.ask(QUESTION, per_item_outcome="labelled")
    qid = asked["question_id"]
    # r reads `eng` and `P`'s list leaves r out.
    assert (asked["withheld"], asked["withheld_from_readers"]) == (None, 1), asked
    # Addressed to x, the run's person: l lists it among every question, not among those
    # for l.
    assert await at.served_to("l", qid) == every_read(1) | {"for_me": False, "worklist": False}
    assert await at.served_to("r", qid) == no_read(0)
    # Listing the question recorded its item for l. Share the answer under that list too.
    out = await at.answer(
        "l", qid, choice="other", text="Raise it by two percent", per_item_outcome="labelled"
    )
    assert out.status_code == 200 and out.json()["answer"]["decision_key"] == "", out.text
    polled = (await at.poll("x", qid)).json()
    assert polled["answer"]["label"] == "Raise it by two percent", polled
    assert not (await at.served_to("r", qid))["get"]


async def test_an_answer_whose_items_its_question_does_not_carry_reads_as_answered_privately(
    asking: Asking,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """l read `P` and labels the answer. x reads the answer. r reads only the question."""
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    at = asking
    await at.read("l", at.w.item_p)
    qid = (await at.ask(QUESTION))["question_id"]
    out = await at.answer("l", qid, choice="b", per_item_outcome="labelled")
    assert out.status_code == 200 and out.json()["withheld_from_readers"] == 1, out.text
    private = {"answered_privately": True}
    seen = await at.task("r", qid)
    assert seen is not None and seen["outcome"] == private
    assert (await at.served_to("r", qid))["list"]
    whole = await at.task("x", qid)
    assert whole is not None and whole["outcome"]["choice"] == "b"
    assert "answer_set" not in whole["outcome"]
    assert (await at.poll("x", qid)).json()["answer"]["label"] == "Raise it now"


async def test_a_kept_answer_is_private_even_to_the_asker(
    asking: Asking,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start with a fresh session. Even asking an earlier question can serve x an item."""
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    at = asking
    await at.read("l", at.w.item_p)
    qid = (await at.ask("Which supplier do we ask first?"))["question_id"]
    out = await at.answer("l", qid, choice="b")
    assert out.status_code == 200, out.text
    held = out.json()["withheld"]
    assert held["kept_in"] == {"namespace": ENG, "user_id": "l"}
    for who in ("x", "r"):
        seen = await at.task(who, qid)
        assert seen is not None and seen["outcome"] == {"answered_privately": True}, who
    polled = (await at.poll("x", qid)).json()
    assert polled["status"] == "answered" and polled["answer"]["answered_privately"], polled
    own = await at.task("l", qid)
    assert own is not None and own["outcome"]["kept_for"] == "l"


async def test_a_question_tells_a_reader_its_items_leave_out_nothing(
    asking: Asking,  # noqa: F811
) -> None:
    """Fails when a read of a writer of the question's namespace whom the question's items
    leave out names any of its text: x read `P`, then asked one question kept for x and
    one labelled for the readers `P`'s list admits. r, on neither, reads nothing of either
    through any question or task read and cannot answer either; l reads nothing of the
    kept one. Each read ends in 200 or 404. The control: x reads both."""
    at = asking
    nonce = {how: f"zqcanary{uuid.uuid4().hex[:10]}" for how in ("kept", "labelled")}
    await at.read("x", at.w.item_p)
    asked = {}
    for how, n in nonce.items():
        out = await at.ask(
            f"Do we hold the {n} list price?",
            context=f"The {n} supplier raised its prices.",
            per_item_outcome=how,
        )
        asked[how] = out["question_id"]
    listed = {"namespace": ENG, "inbox": INBOX}
    reads: list[tuple[str, dict[str, Any]]] = [
        ("task.list", listed),
        ("task.list", {**listed, "for_me": True}),
        ("task.list", {**listed, "fields": ["task_id", "title", "brief", "outcome"]}),
        ("task.counts", {"namespace": ENG, "question_namespaces": [ENG]}),
        ("namespace.worklist", {"namespace": ENG, "kinds": ["question"], "fresh": True}),
        ("run.get", {"namespace": ENG, "run_id": at.run_id}),
        (
            "decision.precedents",
            {"namespace": ENG, "agent": "a", "query": "list price", "category": "question"},
        ),
    ]
    for qid in asked.values():
        polled = {"namespace": ENG, "agent": "a", "question_id": qid}
        reads += [
            ("task.get", {"namespace": ENG, "task_id": qid}),
            ("task.history", {"namespace": ENG, "task_id": qid}),
            ("question.ask", polled),
            ("question.ask", {**polled, "to": INBOX}),
            ("question.answer", {**polled, "choice": "a"}),
        ]
    for who, hidden in (("r", ("kept", "labelled")), ("l", ("kept",))):
        for op, body in reads:
            r = await at.post(who, op, body)
            assert r.status_code in (200, 404), (who, op, r.status_code, r.text[:300])
            assert not any(nonce[h] in r.text for h in hidden), (who, op, r.text[:300])
    for how, qid in asked.items():
        r = await at.post("x", "task.get", {"namespace": ENG, "task_id": qid})
        assert nonce[how] in r.text, (how, r.text[:300])


async def test_a_bots_question_answers_the_same_whether_or_not_a_reader_is_left_out(
    asking: Asking,  # noqa: F811
) -> None:
    """Fails when the answer to bot w's question tells the bot whether a reader of the
    inbox is left out: one run of w read `P`, which leaves r out, the other a copy every
    reader of `eng` is on, and both questions are labelled with the same `withheld`."""
    at = asking
    everyone = await _mirrored_copy.document(
        at.w.org,
        at.w.p.mirror,
        f"gdrive:price-list#{at.w.p.source}",
        "# Price list\n\nThe current prices.\n",
        title="Price list",
        access_json=to_json(AccessList(emails=tuple(email(p) for p in ("x", "l", "r")))),
        tags=("source-id:" + at.w.p.source,),
    )
    sent = {"Authorization": f"Bearer {at.w.tokens['w']}"}

    async def asked(item: ItemRef, question: str) -> dict[str, Any]:
        run = await at.w.http.post(
            "/v1/run.begin",
            json={"org": at.w.org, "namespace": ENG, "agent": AGENT, "goal": "Price"},
            headers=sent,
        )
        assert run.status_code == 200, run.text[:400]
        rid = str(run.json()["run_id"])
        await run_reads.begin(at.w.org, rid, WRITER)
        row = run_reads._row(
            at.w.org, f"run:{rid}", ITEM, item.mirror, 0, "", WRITER,
            run_reads.Ident(actor=WRITER.subject), item=item.source_uri,
        )  # fmt: skip
        await run_reads.store.insert([row])
        body = {"namespace": ENG, "agent": AGENT, "run_id": rid, "question": question}
        r = await at.w.http.post(
            "/v1/question.ask",
            json={"org": at.w.org, **body, "options": OPTIONS, "recommended": "a"},
            headers={**sent, "X-Loom-Run-Id": rid},
        )
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    outside = await asked(at.w.item_p, QUESTION)
    inside = await asked(ItemRef(at.w.p.mirror, str(everyone["source_uri"])), "Which supplier?")
    assert outside["withheld"] is not None, outside
    assert json.dumps(outside["withheld"], sort_keys=True) == json.dumps(
        inside["withheld"], sort_keys=True
    )
    assert outside["withheld_from_readers"] is inside["withheld_from_readers"] is None
    assert await at.served_to("r", outside["question_id"]) == no_read(1)
    assert (await at.served_to("r", inside["question_id"]))["get"]
