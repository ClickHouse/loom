"""A dry run of an answer drawn from per-item reads answers how it would be stored and
changes nothing, in this process over HTTP (`per_item_questions`): x's run asked the
people of `eng` before any per-item read, then x read the copy `Q`, whose list names x
alone.

`question.answer` with `dry_run` answers the answer kept for x, and leaves the question,
its events, the decisions of `eng`, the label tables and the item reads as they were.
The answer itself is then kept for x, as the dry run said.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.per_item_questions import (  # noqa: F401 — fixture reuse
    ENG,
    Asking,
    asking,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# What each count reads, for the question `id` of the org `org`: every statement reads
# every version, so a row written and folded away still counts.
_STATE = {
    "question": "SELECT count() AS n, max(version) AS v FROM loom.tasks"
    " WHERE org = {org:String} AND task_id = toUUID({id:String})",
    "events": "SELECT count() AS n, max(seq) AS v FROM loom.task_events"
    " WHERE org = {org:String} AND task_id = toUUID({id:String})",
    "memory": "SELECT count() AS n, 0 AS v FROM loom.memory WHERE org = {org:String}",
    "label_sets": "SELECT count() AS n, 0 AS v FROM loom.label_sets WHERE org = {org:String}",
    "item_sets": "SELECT count() AS n, 0 AS v FROM loom.label_item_sets WHERE org = {org:String}",
    "run_reads": "SELECT count() AS n, 0 AS v FROM loom.run_reads WHERE org = {org:String}",
}


async def _state(at: Asking, question_id: str) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for name, sql in _STATE.items():
        row: Any = await at.w.store.query_one(
            f"{sql} SETTINGS select_sequential_consistency = 1",
            {"org": at.w.org, "id": question_id},
        )
        out[name] = (int(row["n"]), int(row["v"]))
    return out


async def test_a_dry_run_answers_the_kept_outcome_and_changes_nothing(
    asking: Asking,  # noqa: F811
) -> None:
    at = asking
    qid = (await at.ask("Do we hold the list price next quarter?"))["question_id"]
    await at.read("x", at.w.item_q)
    before = await _state(at, qid)
    dry = await at.answer("x", qid, choice="b", dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    out = dry.json()
    assert out["dry_run"] is True and out["answer"]["decision_key"] == "", out
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    assert await _state(at, qid) == before
    task = await at.task("x", qid)
    assert task is not None and task["status"] == "blocked"

    done = await at.answer("x", qid, choice="b")
    assert done.status_code == 200 and done.json()["withheld"] == out["withheld"], done.text
    task = await at.task("x", qid)
    assert task is not None and task["outcome"]["kept_for"] == "x"
