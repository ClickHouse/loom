"""Questions asked and answered after per-item reads, in this process over HTTP on a server
that requires a token (`per_item_writes`).

x runs an agent in `eng` and asks the people of `eng`, x, l and r, each a writer there
with a token of a sign-in session. `P`'s list names x and l, `Q`'s names x alone. A
person's reads of a copy are item entries under the writer identity key of that person's
sign-in session, as a read of the copy records them (`read`). `served_to` reads one
question through every read a person has: the inbox list with and without `for_me`,
`task.get`, `task.counts`, the worklist, `run.get` and the asker's poll. The cases read
the stored rows from ClickHouse, so they skip under the Postgres authority, as `served`
does.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest_asyncio

from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM
from tests.integration._resources import grant_rows
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    PerItemWorld,
    Writes,
    per_item,
    served,
    writes,
)

INBOX = f"questions-{ENG}"
OPTIONS = [
    {"id": "a", "label": "Hold the list price", "why": "the quarter is booked"},
    {"id": "b", "label": "Raise it now", "why": "costs rose"},
]
# Each person's writer token's sign-in session, whose writer identity key holds their
# item reads.
SESSIONS = {"x": SESSION, "l": "s-questions-l", "r": "s-questions-r"}
# The person's writer token in `PerItemWorld.tokens`.
WRITER = {"x": "xw", "l": "lw", "r": "rw"}


@dataclass
class Asking:
    """The per-item world with x's run (`run_id`) and every person's writer token."""

    w: PerItemWorld
    run_id: str

    async def post(self, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
        sent = {"Authorization": f"Bearer {self.w.tokens[WRITER[who]]}"}
        return await self.w.http.post(f"/v1/{op}", json={"org": self.w.org, **body}, headers=sent)

    async def ok(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(who, op, body)
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def read(self, who: str, *items: ItemRef) -> None:
        """`who`'s reads of `items`, as item entries under their writer identity key."""
        p = principal_of(Claims(who, token_id=f"jti-{who}-writer", person=who))
        ident = run_reads.Ident(actor=who)
        key = f"wid:ses:{SESSIONS[who]}"
        rows = [
            run_reads._row(
                self.w.org,
                key,
                ITEM,
                i.mirror,
                0,
                "",
                p,
                ident,
                item=i.source_uri,
                reader_person=who,
            )
            for i in items
        ]
        await run_reads.store.insert(rows)

    async def ask(self, question: str, **more: Any) -> dict[str, Any]:
        """x's question on x's run, into `eng`'s question inbox."""
        body = {
            "namespace": ENG,
            "agent": AGENT,
            "run_id": self.run_id,
            "question": question,
            "context": "The supplier raised its prices.",
            "options": OPTIONS,
            "recommended": "a",
            "recommended_reason": "The quarter is booked.",
            **more,
        }
        return await self.ok("x", "question.ask", body)

    async def poll(self, who: str, question_id: str) -> httpx.Response:
        body = {"namespace": ENG, "agent": AGENT, "question_id": question_id, "to": INBOX}
        return await self.post(who, "question.ask", body)

    async def answer(self, who: str, question_id: str, **more: Any) -> httpx.Response:
        body = {"namespace": ENG, "agent": "loom-ui", "question_id": question_id, **more}
        return await self.post(who, "question.answer", {"choice": "a", **body})

    async def task(self, who: str, question_id: str) -> dict[str, Any] | None:
        got = await self.ok(who, "task.get", {"namespace": ENG, "task_id": question_id})
        return got["task"] if got["found"] else None

    async def served_to(self, who: str, question_id: str) -> dict[str, Any]:
        """What each read of `who` serves of the question: whether the inbox lists it with
        and without `for_me`, `task.get` finds it, the worklist and `run.get` name it and
        the poll answers it, and how many open questions `task.counts` counts."""
        listed = {"namespace": ENG, "inbox": INBOX, "kinds": ["question"]}
        every = await self.ok(who, "task.list", listed)
        mine = await self.ok(who, "task.list", {**listed, "for_me": True})
        counts = await self.ok(who, "task.counts", {"namespace": ENG, "question_namespaces": [ENG]})
        worklist = await self.ok(
            who, "namespace.worklist", {"namespace": ENG, "kinds": ["question"], "fresh": True}
        )
        run = await self.ok(who, "run.get", {"namespace": ENG, "run_id": self.run_id})
        polled = await self.poll(who, question_id)
        assert polled.status_code in (200, 404), polled.text[:400]
        return {
            "list": question_id in {t["task_id"] for t in every["tasks"]},
            "for_me": question_id in {t["task_id"] for t in mine["tasks"]},
            "get": await self.task(who, question_id) is not None,
            "worklist": question_id in {e["target_key"] for e in worklist["entries"]},
            "run": question_id in {q["question_id"] for q in run["questions"]},
            "poll": polled.status_code == 200,
            "open": sum(int(q["n"]) for q in counts["questions"]),
        }


def every_read(open_questions: int) -> dict[str, Any]:
    """`served_to` of a question every read serves, with `open_questions` counted."""
    return dict.fromkeys(("list", "for_me", "get", "worklist", "run", "poll"), True) | {
        "open": open_questions
    }


def no_read(open_questions: int) -> dict[str, Any]:
    """`served_to` of a question no read serves, with `open_questions` counted."""
    return dict.fromkeys(("list", "for_me", "get", "worklist", "run", "poll"), False) | {
        "open": open_questions
    }


@pytest_asyncio.fixture
async def asking(writes: Writes, mint_test_token: Any) -> Asking:  # noqa: F811
    """l and r as writers of `eng`, beside x, each with a writer token of a sign-in
    session, and x's run in `eng`."""
    w = writes.w
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {"org": w.org, "namespace": ENG, "subject": who, "role": "writer", "version": 2}
            | granted
            for who in ("l", "r")
        ],
    )
    for who in ("l", "r"):
        w.tokens[WRITER[who]] = mint_test_token(
            org=w.org,
            namespaces=[ENG],
            roles=["writer"],
            subject=who,
            is_service_account=False,
            session_id=SESSIONS[who],
            first_party=True,
        )
    begun = Asking(w, "")
    out = await begun.ok(
        "x",
        "run.begin",
        {
            "namespace": ENG,
            "agent": AGENT,
            "run_id": f"run-{uuid.uuid4().hex[:8]}",
            "goal": "Price the next quarter",
            "environment": "claude-code",
            "presence": "off",
        },
    )
    begun.run_id = str(out["run_id"])
    return begun
