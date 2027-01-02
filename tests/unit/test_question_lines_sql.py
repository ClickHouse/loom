"""The question statements' line rule as real SQL on clickhouse-local, over `loom.tasks` as
schema.sql has it: a kept question, which names its readers, is listed, counted and pulled
only by a caller whose identities it names; a labelled one is left out by a refused set or
`every`; a namespace count binds the refused sets (`question_line_sets`, then `left.sets`)
and answers one row per group; a run's count groups by the labelled questions' item set;
the inbox count correction answers the rows whose readers leave the caller out as
`hidden`; the sixth-question limit read counts every open question; and a run's questions
read binds the namespaces they wait in."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.tasks.store import questions as store
from server.tasks.store import repo
from server.tasks.store.rows import LeftOut
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG = "acme"
PAT = "pat@example.com"
KIM = "kim@example.com"
ASKER = "sub:agent-1"
KEPT, LABELLED = 5, 7


def _question(task_id: str, created: str, **line: Any) -> dict[str, Any]:
    brief = {"v": 1, "run_id": "run-1", "run_namespace": "team", "addressed_to": ""}
    return {
        "org": ORG,
        "inbox": "questions-team",
        "namespace": "team",
        "task_id": task_id,
        "kind": "question",
        "status": "blocked",
        "blocked_on": "human",
        "title": "Which image?",
        "brief": json.dumps(brief),
        "from_agent": "agent-1",
        "from_subject": "agent-1",
        "version": 1,
        "created_at": created,
        "is_deleted": 0,
        **line,
    }


IDS = {
    "plain": "00000000-0000-0000-0000-000000000001",
    "kept": "00000000-0000-0000-0000-000000000002",
    "labelled": "00000000-0000-0000-0000-000000000003",
}


@pytest.fixture
async def ch(tmp_path: Path) -> clickhouse_local.KeptCH:
    db = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("tasks"), clickhouse_local.ddl("task_inboxes")
    )
    inbox = {"org": ORG, "inbox": "questions-team", "owner_agent": "q", "owner_namespace": "team"}
    await db.insert("loom.task_inboxes", [inbox])
    await db.insert(
        "loom.tasks",
        [
            _question(IDS["plain"], "2026-06-01 12:00:01"),
            _question(
                IDS["kept"],
                "2026-06-01 12:00:02",
                item_set_id=KEPT,
                kept_person=PAT,
                readers=[PAT, ASKER],
            ),
            _question(IDS["labelled"], "2026-06-01 12:00:03", item_set_id=LABELLED),
        ],
    )
    return db


def _named(rows: list[Any]) -> set[str]:
    by_id = {v: k for k, v in IDS.items()}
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
    ch: clickhouse_local.KeptCH, left: LeftOut, served: set[str]
) -> None:
    listed = await store.open_for_namespace(ORG, "team", [], limit=10, left=left, ch=ch)
    assert _named(listed) == served
    assert (
        _named(await store.for_run(ORG, "team", "run-1", nss=["team"], left=left, ch=ch)) == served
    )
    tasks = await repo.list_tasks(ORG, inbox="questions-team", left_out=left, ch=ch)
    assert _named(tasks) == served


async def test_a_runs_questions_read_binds_the_namespaces_they_wait_in(
    ch: clickhouse_local.KeptCH,
) -> None:
    """A question asked with `to` waits in its inbox owner's namespace: the read of the
    run's namespaces names it, a page at a time after the last name of the one before,
    and a read of the run's questions that does not bind that namespace leaves it out
    before its limit."""
    routed = "00000000-0000-0000-0000-000000000004"
    row = _question(routed, "2026-06-01 12:00:04", inbox="questions-ops", namespace="ops")
    await ch.insert("loom.tasks", [row])
    assert await store.run_namespaces(ORG, "team", "run-1", limit=10, ch=ch) == ["ops", "team"]
    assert await store.run_namespaces(ORG, "team", "run-1", limit=1, ch=ch) == ["ops"]
    assert await store.run_namespaces(ORG, "team", "run-1", after="ops", limit=1, ch=ch) == ["team"]
    assert await store.run_namespaces(ORG, "team", "run-1", after="team", limit=1, ch=ch) == []
    newest = await store.for_run(ORG, "team", "run-1", nss=["team"], limit=1, ch=ch)
    assert _named(newest) == {"labelled"}
    newest = await store.for_run(ORG, "team", "run-1", nss=["ops", "team"], limit=1, ch=ch)
    assert [str(r["task_id"]) for r in newest] == [routed]


async def test_the_limit_read_counts_every_open_question_with_its_line(
    ch: clickhouse_local.KeptCH,
) -> None:
    rows = await store.open_for_run(ORG, "team", "run-1", limit=10, ch=ch)
    assert [_named([r]).pop() for r in rows] == ["plain", "kept", "labelled"]
    kept = rows[1]
    assert (kept["item_set_id"], kept["kept_person"], kept["readers"]) == (
        KEPT,
        PAT,
        [PAT, ASKER],
    )


async def test_a_namespace_count_binds_the_refused_sets_and_answers_a_row_per_group(
    ch: clickhouse_local.KeptCH,
) -> None:
    assert await store.question_line_sets(ORG, ["team"], ch=ch) == [LABELLED]
    assert await store.question_line_sets(ORG, [], ch=ch) == []

    async def counted(left: LeftOut) -> list[tuple[str, int]]:
        rows = await store.question_counts(ORG, ["team"], [], left=left, ch=ch)
        return [(str(r["inbox"]), int(r["n"])) for r in rows]

    assert await counted(LeftOut(readers=(PAT,))) == [("questions-team", 3)]
    assert await counted(LeftOut(readers=(KIM,))) == [("questions-team", 2)]
    assert await counted(LeftOut(sets=(LABELLED,), readers=(KIM,))) == [("questions-team", 1)]


async def test_a_runs_count_groups_by_the_labelled_questions_item_set(
    ch: clickhouse_local.KeptCH,
) -> None:
    async def groups(left: LeftOut) -> dict[int, int]:
        rows = await store.open_counts_by_run(ORG, ["run-1"], left=left, ch=ch)
        return {int(r["line_set"]): int(r["n"]) for r in rows}

    assert await groups(LeftOut(readers=(PAT,))) == {0: 2, LABELLED: 1}
    assert await groups(LeftOut(readers=(KIM,))) == {0: 1, LABELLED: 1}


async def test_the_inbox_count_correction_answers_the_hidden_rows(
    ch: clickhouse_local.KeptCH,
) -> None:
    async def pairs(readers: tuple[str, ...] | None) -> set[tuple[int, int, int]]:
        rows = await repo.labelled_counts(ORG, inbox="questions-team", readers=readers, ch=ch)
        return {(r["item_set_id"], r["hidden"], r["n"]) for r in rows}

    assert await pairs((KIM,)) == {(0, 1, 1), (LABELLED, 0, 1)}
    assert await pairs((PAT,)) == {(LABELLED, 0, 1)}
    assert await pairs(None) == {(LABELLED, 0, 1)}
