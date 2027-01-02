"""The question statements' line rule under the Postgres authority, on a database of the
test's own (LOOM_PG_DSN; server/tasks/store/pg_tasks.py, migration 182_question_readers.sql):
a kept question, which names its readers, is listed and counted by no caller its readers
leave out; a labelled one is left out by a refused set or `every`; a namespace count binds
the refused sets and answers one row per group; a run's count groups by the labelled
questions' item set; the inbox count correction answers the rows whose readers leave the
caller out as `hidden`; a pull binds the caller's identities; and a kept question's
created event carries its readers on the outbox row that task_events takes."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.settings import settings
from server.tasks.app import common
from server.tasks.domain.questions import QUESTION_KIND
from server.tasks.store import pg_task_outbox, pg_tasks
from server.tasks.store.rows import LeftOut
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "acme"
PAT = "pat@example.com"
KIM = "kim@example.com"
ASKER = "sub:agent-1"
KEPT, LABELLED = 5, 7
START = datetime(2026, 6, 1, 12, tzinfo=UTC)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


def _question(n: int, **line: Any) -> dict[str, Any]:
    brief = {"v": 1, "run_id": "run-1", "run_namespace": "team", "addressed_to": ""}
    return {
        "org": ORG,
        "inbox": "questions-team",
        "namespace": "team",
        "task_id": str(uuid.uuid4()),
        "kind": QUESTION_KIND,
        "priority": 2,
        "disclosure": "internal",
        "status": "blocked",
        "reason": "",
        "blocked_on": "human",
        "not_before": None,
        "resume_at": None,
        "deadline": None,
        "defer_count": 0,
        "title": "Which image?",
        "brief": json.dumps(brief),
        "from_agent": "agent-1",
        "from_subject": "agent-1",
        "origin": "",
        "parent_task_id": None,
        "idempotency_key": "",
        "owner": "",
        "attempt": 0,
        "fence": 0,
        "lease_until": None,
        "outcome": "{}",
        "last_actor": "process:agent-1",
        "created_at": START + timedelta(seconds=n),
        "item_set_id": 0,
        "kept_person": "",
        "readers": [],
        **line,
    }


@pytest.fixture
async def asked(dsn: str) -> dict[str, str]:
    """A plain question, one kept for pat and asked by agent-1, and a labelled one: their
    ids by name. The kept one is created as question.ask creates it, with its event."""
    plain, labelled = _question(1), _question(3, item_set_id=LABELLED)
    kept = _question(2, item_set_id=KEPT, kept_person=PAT, readers=[PAT, ASKER])
    async with pg_tasks.writing() as w:
        await pg_tasks.create(w, plain)
        await pg_tasks.create(w, labelled)
    created = await common._create_pg(
        kept,  # type: ignore[arg-type]
        actor="process:agent-1",
        agent="agent-1",
        patch={"kind": QUESTION_KIND},
    )
    assert created is not None
    return {"plain": plain["task_id"], "kept": kept["task_id"], "labelled": labelled["task_id"]}


def _named(asked: dict[str, str], rows: list[Any]) -> set[str]:
    by_id = {v: k for k, v in asked.items()}
    return {by_id[str(r["task_id"])] for r in rows}


@pytest.mark.parametrize(
    ("left", "served"),
    [
        (LeftOut(readers=(KIM,)), {"plain", "labelled"}),
        (LeftOut(readers=(PAT,)), {"plain", "kept", "labelled"}),
        (LeftOut(readers=(ASKER,)), {"plain", "kept", "labelled"}),
        (LeftOut(readers=()), {"plain", "labelled"}),
        (LeftOut(sets=(LABELLED,), readers=(KIM,)), {"plain"}),
        (LeftOut(every=True, readers=(PAT,)), {"plain", "kept"}),
        (LeftOut(), {"plain", "kept", "labelled"}),
    ],
)
async def test_the_question_reads_leave_out_what_the_caller_is_not_served(
    asked: dict[str, str], left: LeftOut, served: set[str]
) -> None:
    listed = await pg_tasks.namespace_open_questions(ORG, "team", [], limit=10, left=left)
    assert _named(asked, listed) == served
    of_run = await pg_tasks.run_questions(ORG, "team", "run-1", nss=["team"], limit=10, left=left)
    assert _named(asked, of_run) == served
    tasks = await pg_tasks.list_tasks(ORG, inbox="questions-team", left_out=left)
    assert _named(asked, tasks) == served


async def test_the_limit_read_counts_every_open_question_with_its_line(
    asked: dict[str, str],
) -> None:
    rows = await pg_tasks.run_open_questions(ORG, "team", "run-1", limit=10)
    assert [_named(asked, [r]).pop() for r in rows] == ["plain", "kept", "labelled"]
    assert (rows[1]["item_set_id"], rows[1]["kept_person"], rows[1]["readers"]) == (
        KEPT,
        PAT,
        [PAT, ASKER],
    )


async def test_a_namespace_count_binds_the_refused_sets_and_answers_a_row_per_group(
    asked: dict[str, str],
) -> None:
    assert await pg_tasks.question_line_sets(ORG, ["team"]) == [LABELLED]

    async def counted(left: LeftOut) -> list[tuple[str, int]]:
        rows = await pg_tasks.question_counts(ORG, ["team"], [], limit=10, left=left)
        return [(str(r["inbox"]), int(r["n"])) for r in rows]

    assert await counted(LeftOut(readers=(PAT,))) == [("questions-team", 3)]
    assert await counted(LeftOut(readers=(KIM,))) == [("questions-team", 2)]
    assert await counted(LeftOut(sets=(LABELLED,), readers=(KIM,))) == [("questions-team", 1)]


async def test_a_runs_count_groups_by_the_labelled_questions_item_set(
    asked: dict[str, str],
) -> None:
    async def groups(left: LeftOut) -> dict[int, int]:
        rows = await pg_tasks.open_questions_by_run(ORG, ["run-1"], left=left)
        return {int(r["line_set"]): int(r["n"]) for r in rows}

    assert await groups(LeftOut(readers=(PAT,))) == {0: 2, LABELLED: 1}
    assert await groups(LeftOut(readers=(KIM,))) == {0: 1, LABELLED: 1}


async def test_the_inbox_count_correction_answers_the_hidden_rows(
    asked: dict[str, str],
) -> None:
    async def pairs(readers: tuple[str, ...] | None) -> set[tuple[int, int, int]]:
        rows = await pg_tasks.labelled_counts(ORG, inbox="questions-team", readers=readers)
        return {(r["item_set_id"], r["hidden"], r["n"]) for r in rows}

    assert await pairs((KIM,)) == {(0, 1, 1), (LABELLED, 0, 1)}
    assert await pairs((PAT,)) == {(LABELLED, 0, 1)}
    assert await pairs(None) == {(LABELLED, 0, 1)}


async def test_a_pull_claims_no_task_whose_readers_leave_the_caller_out(dsn: str) -> None:
    """No question is ever todo; a todo row with readers stands in for one, so the pull's
    readers condition is run."""
    named = _question(1, kind="fix", status="todo", blocked_on="", inbox="work")
    held = _question(
        2,
        kind="fix",
        status="todo",
        blocked_on="",
        inbox="work",
        item_set_id=KEPT,
        kept_person=PAT,
        readers=[PAT],
    )
    async with pg_tasks.writing() as w:
        await pg_tasks.create(w, named)
        await pg_tasks.create(w, held)

    async def pull(readers: tuple[str, ...]) -> set[str]:
        async with pg_tasks.writing() as w:
            got = await pg_tasks.pull(
                w,
                ORG,
                "work",
                limit=5,
                owner="bot",
                lease_seconds=60,
                actor="process:bot",
                admitted=None,
                readers=readers,
            )
        return {str(t["task_id"]) for t in got}

    assert await pull((KIM,)) == {named["task_id"]}
    assert await pull((PAT,)) == {held["task_id"]}


async def test_a_kept_questions_event_carries_its_readers(asked: dict[str, str]) -> None:
    (created,) = await pg_task_outbox.history(ORG, asked["kept"], limit=5)
    assert (created["item_set_id"], created["kept_person"]) == (KEPT, PAT)
    assert created["readers"] == [PAT, ASKER]
