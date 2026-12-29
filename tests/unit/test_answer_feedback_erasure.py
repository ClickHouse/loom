"""Erasure reaches loom.answer_feedback: a namespace erasure deletes every answer asked in
or reading the namespace, with its labels; a user erasure the rows that name the user
under any spelling; the census counts both, and both sagas run the step."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.erasure.app import saga_steps
from server.erasure.store import census, mutations, predicates, steps_ledgers
from server.memory.domain.trust import names_user

TABLE = "loom.answer_feedback"


def test_the_census_counts_the_table_for_both_scopes() -> None:
    (substrate,) = [s for s in census._CENSUS if s.table == TABLE]
    assert (substrate.ns_step, substrate.user_step) == (
        "answer_feedback.delete",
        "answer_feedback.delete",
    )
    assert substrate.ns_pred == predicates.FEEDBACK_NS_EQ
    assert substrate.user_pred == predicates.FEEDBACK_PERSON_UP_TO
    assert substrate.sequential
    assert TABLE in mutations.LIGHTWEIGHT_PURGE_TABLES


def test_a_namespace_list_reads_the_answers_asked_in_or_reading_any_of_them() -> None:
    assert predicates.FEEDBACK_NS_EQ == (
        "(namespace = {ns:String} OR has(namespaces_read, {ns:String}))"
    )
    assert mutations.ns_list_predicate(predicates.FEEDBACK_NS_EQ) == (
        "(namespace IN {ns:Array(String)} OR hasAny(namespaces_read, {ns:Array(String)}))"
    )


def test_the_user_predicate_names_labeler_asker_actor_and_a_user_audience() -> None:
    person = predicates.FEEDBACK_PERSON
    for column in ("user_id", "audience"):
        assert column in person, column
    # A person's key and a principal of automation, each read as `names_user` reads one.
    for column in ("labeler", "actor"):
        assert names_user(column) in person, column
    assert predicates.FEEDBACK_PERSON_UP_TO.startswith(f"({person} AND ")
    assert "toStartOfSecond(ts) <= {recorded_at:DateTime}" in predicates.FEEDBACK_PERSON_UP_TO


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any], bool]]:
    seen: list[tuple[str, str, dict[str, Any], bool]] = []

    async def delete_scoped(
        table: str, *, org: str, scope_where: str, params: dict[str, Any], ch: Any
    ) -> int:
        seen.append((table, scope_where, params, sequential_reads_active()))
        return 1

    monkeypatch.setattr(steps_ledgers, "delete_scoped", delete_scoped)
    return seen


async def test_the_namespace_step_deletes_by_home_or_read_namespace(
    deletes: list[tuple[str, str, dict[str, Any], bool]],
) -> None:
    assert await steps_ledgers.delete_answer_feedback_by_namespace("acme", "policies") == 1
    assert deletes == [(TABLE, predicates.FEEDBACK_NS_EQ, {"ns": "policies"}, True)]


async def test_the_user_step_deletes_under_every_folded_spelling(
    deletes: list[tuple[str, str, dict[str, Any], bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def folded_spellings(org: str, user_id: str) -> list[str]:
        return [user_id.lower(), "ada.l@example.com"]

    monkeypatch.setattr(saga_steps, "folded_spellings", folded_spellings)
    await saga_steps._step_delete_answer_feedback_by_user("acme", "Ada@example.com")
    assert deletes == [
        (
            TABLE,
            predicates.FEEDBACK_PERSON,
            {"spellings": ["ada@example.com", "ada.l@example.com"]},
            True,
        )
    ]


@pytest.mark.parametrize("steps", [saga_steps._LATE_STEPS_NS, saga_steps._LATE_STEPS_USER])
def test_both_sagas_run_the_step(steps: tuple[Any, ...]) -> None:
    assert "answer_feedback.delete" in [name for name, _ in steps]
