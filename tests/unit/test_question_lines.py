"""Questions asked and answered after a per-item read, over the in-memory task store of
test_questions_ask.py: a kept question names its readers (its person and its asker) and
reaches them alone, with every event it logs; a labelled one names none; no question
carries an item before every build reads question lines. An answer that carries items
records no decision and leaves the question served to every reader it was: it stays on
the question, read whole by the readers its items admit, or kept for its answerer, and
read as answered privately by every other reader. Its words meet the blacklist first. A
dry run records nothing and answers where the answer would be kept. The line each write
stores is set by the test (`lines`), as is the request's identities; the reads' candidate
filter, the event's line and the count folds are checked alone."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import machines
from server.core import instances, request_work
from server.core.errors import NotFoundError, OverloadedError
from server.core.label_scope import (
    LINE_PER_ITEM_MIGRATION,
    QUESTION_READERS_MIGRATION,
    ItemRef,
)
from server.memory.api.models_labels import WITHHELD_MESSAGES, KeptIn, Withheld
from server.memory.app import blacklist_guard, labels
from server.memory.app.labels import NO_LINE, Line
from server.memory.domain.labels import LabelSet, Resolved
from server.tasks.api.models_question import QuestionAnswer
from server.tasks.app import common, per_item, questions
from server.tasks.domain.questions import ANSWER_SET, HELD_OUTCOME_KEYS, KEPT_FOR, PRIVATE_ANSWER
from server.tasks.store import repo, rows
from server.tasks.store.rows import LeftOut
from tests.unit.test_questions_answer import answer
from tests.unit.test_questions_ask import (  # noqa: F401 — fixtures
    NS,
    ORG,
    RUN,
    World,
    _pattern,
    ask,
    fake,
    world,
)

PERSON = "pat@example.com"
OTHER = "kim@example.com"
ASKER = "agent-1"


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The line each write stores: `ask`, and `answer` for the answerer's own (None: it
    drew on no item, and keeps the question's line, described by `left`), joined with the
    question's as `labels.line_label` joins them, and refused, as it refuses them, before
    every build runs the migration the call names; the identities the request holds a
    line by (`held`) and its token subject (`subject`); whether every build reads question
    lines (`fleet`); the item sets the request's check refuses (`refused`); each call's
    op, migration and `for_person` (`calls`)."""
    state = SimpleNamespace(
        ask=NO_LINE,
        answer=None,
        left=None,
        held=(PERSON,),
        subject=ASKER,
        fleet=True,
        refused=frozenset(),
        contexts=[],
        calls=[],
    )

    async def line_label(
        ctx: Any,
        *,
        stored: Line = NO_LINE,
        migration: int = LINE_PER_ITEM_MIGRATION,
        for_person: bool = False,
    ) -> Line:
        state.contexts.append(ctx)
        state.calls.append((ctx.op.name, migration, for_person))
        own = state.ask if ctx.op.name == "question.ask" else state.answer
        if own is not None and own.item_set_id:
            await machines.require_fleet_cached(migration)
        if ctx.op.name == "question.ask":
            return own
        if own is None:
            return dataclasses.replace(stored, left=state.left if stored.item_set_id else None)
        kept = stored.kept_person or own.kept_person
        return Line(own.item_set_id, kept, own.label)

    async def fleet_at_cached(migration: int) -> bool:
        return state.fleet or migration != QUESTION_READERS_MIGRATION

    def identities() -> tuple[str, ...]:
        return (*state.held, per_item.poster_reader(state.subject))

    async def refused_sets(org: str, found: Any) -> frozenset[int]:
        sets = {int(r["item_set_id"]) for r in found if per_item.labelled(r)}
        return frozenset(sets & state.refused)

    monkeypatch.setattr(labels, "line_label", line_label)
    monkeypatch.setattr(per_item, "refused_sets", refused_sets)
    monkeypatch.setattr(labels, "line_holders", lambda: state.held)
    monkeypatch.setattr(per_item, "identities", identities)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(questions, "_caller_subject", lambda _org: ASKER)
    return state


def _row(world: World, question_id: str) -> dict[str, Any]:  # noqa: F811
    return world.fake.tasks[question_id]


def _events(world: World, question_id: str) -> list[dict[str, Any]]:  # noqa: F811
    return [e for e in world.fake.events if e["task_id"] == question_id]


def _run_store(for_run: Any) -> SimpleNamespace:
    """The run's question reads: `for_run`'s rows, which wait in the run's namespace."""

    async def run_namespaces(
        org: str, namespace: str, run_id: str, *, after: str = "", limit: int
    ) -> list[str]:
        return [namespace] if namespace > after else []

    return SimpleNamespace(run_namespaces=run_namespaces, for_run=for_run)


# --- asking ---------------------------------------------------------------------------------


async def test_a_kept_question_reaches_its_person_and_asker_alone(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    lines.ask = Line(5, PERSON)
    asked = await ask()
    row = _row(world, asked.question_id)
    asker = per_item.poster_reader(ASKER)
    assert (row["item_set_id"], row["kept_person"], row["readers"]) == (5, PERSON, [PERSON, asker])
    (created,) = _events(world, asked.question_id)
    assert (created["item_set_id"], created["readers"]) == (5, [PERSON, asker])
    lines.held, lines.subject = (OTHER,), "agent-2"
    assert await per_item.served(ORG, [row, created]) == []
    assert await per_item.left_out(ORG, row)
    with pytest.raises(NotFoundError):
        await ask(question_id=asked.question_id)
    with pytest.raises(NotFoundError):
        await answer(asked.question_id, "a")
    lines.held, lines.subject = (), ASKER
    assert await per_item.served(ORG, [row]) == [row]
    assert not per_item.private(row)
    polled = await ask(question_id=asked.question_id)
    assert polled.status == "open"


async def test_a_labelled_question_names_no_reader(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    lines.ask = Line(5, "")
    asked = await ask()
    row = _row(world, asked.question_id)
    assert (row["item_set_id"], row["kept_person"], row["readers"]) == (5, "", [])
    assert lines.contexts[0].target == row["namespace"]
    lines.refused = frozenset({5})
    assert await per_item.served(ORG, [row]) == []
    with pytest.raises(NotFoundError):
        await answer(asked.question_id, "a")


async def test_no_question_carries_an_item_before_every_build_reads_question_lines(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """The ask and the answer name the question migration to `labels.line_label`, which
    refuses before it stores anything; the ask also refuses a line no person could read."""
    lines.ask, lines.fleet = Line(5, PERSON), False
    with pytest.raises(OverloadedError) as refused:
        await ask()
    assert refused.value.extra.get("reason") == "rollout_incomplete"
    assert [t for t in world.fake.tasks.values() if t["kind"] == "question"] == []
    lines.ask = NO_LINE
    asked = await ask()
    assert asked.status == "open"
    lines.answer = Line(9, PERSON)
    with pytest.raises(OverloadedError):
        await answer(asked.question_id, "a")
    assert _row(world, asked.question_id)["status"] == "blocked" and world.recorded == []
    assert lines.calls[-1] == ("question.answer", QUESTION_READERS_MIGRATION, False)
    assert ("question.ask", QUESTION_READERS_MIGRATION, True) in lines.calls


# --- answering ------------------------------------------------------------------------------


async def test_an_answer_that_carries_items_stays_on_the_question(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    lines.ask = Line(5, "")
    asked = await ask()
    out = await answer(asked.question_id, "other", text="Pin the image", note="it drifted")
    assert world.recorded == []
    assert (out.answer.label, out.answer.decision_key) == ("Pin the image", "")
    row = _row(world, asked.question_id)
    stored = json.loads(row["outcome"])
    assert set(stored) == set(HELD_OUTCOME_KEYS) and KEPT_FOR not in stored
    assert (stored["text"], stored["note"]) == ("Pin the image", "it drifted")
    assert (row["status"], row["item_set_id"], row["kept_person"]) == ("done", 5, "")
    done = _events(world, asked.question_id)[-1]
    assert json.loads(done["patch"]) == {"outcome_keys": list(HELD_OUTCOME_KEYS)}
    assert done["item_set_id"] == 5
    polled = await ask(question_id=asked.question_id)
    assert polled.answer is not None and not polled.answer.answered_privately
    assert (polled.answer.choice, polled.answer.text) == ("other", "Pin the image")
    assert polled.answer.note == "it drifted" and polled.answer.answered_at is not None
    assert "not as a decision" in polled.next


async def test_the_answerers_own_items_join_the_questions_line(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    lines.ask, lines.answer = Line(5, PERSON), Line(9, PERSON)
    asked = await ask()
    await answer(asked.question_id, "a")
    row = _row(world, asked.question_id)
    assert (row["item_set_id"], row["kept_person"]) == (9, PERSON)
    assert row["readers"] == [PERSON, per_item.poster_reader(ASKER)]
    assert world.recorded == []


async def test_an_answer_kept_for_its_answerer_reads_as_answered_privately(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    asked = await ask()
    lines.answer = Line(9, PERSON)
    out = await answer(asked.question_id, "b", note="see the page")
    assert world.recorded == [] and "kept in your own scope" in out.next
    row = _row(world, asked.question_id)
    stored = json.loads(row["outcome"])
    assert (stored[KEPT_FOR], stored[ANSWER_SET]) == (PERSON, 9)
    assert (row["item_set_id"], row["kept_person"], row["readers"]) == (0, "", [])
    # The event takes the question's line, which is none: it names the outcome's keys.
    done = _events(world, asked.question_id)[-1]
    assert done.get("item_set_id", 0) == 0
    lines.held = (OTHER,)
    polled = await ask(question_id=asked.question_id)
    assert polled.status == "answered"
    assert polled.answer == QuestionAnswer(answered_privately=True)
    assert "Decide without it" in polled.next
    assert common._payload(row).outcome == {"answered_privately": True}  # type: ignore[arg-type]
    # Its holder alone reads it, whatever a reader's check says of its set: none is run.
    assert await per_item.admitted_answers(ORG, [row]) == frozenset()
    keys = [*HELD_OUTCOME_KEYS, KEPT_FOR, ANSWER_SET]
    assert common._event_payload(done).patch == {"outcome_keys": keys}  # type: ignore[arg-type]
    lines.held = (PERSON,)
    mine = await ask(question_id=asked.question_id)
    assert mine.answer is not None and mine.answer.label == "Float on latest"
    assert mine.answer.note == "see the page" and not mine.answer.answered_privately


async def test_an_answer_kept_for_its_answerer_logs_its_event_under_the_questions_line(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """Fails when the `done` event of an answer kept for another identity than a labelled
    question's carries the answer's kept line, which every reader is served as a
    placeholder: a reader the question's items refuse would read the event of a question
    it cannot read."""
    lines.ask = Line(5, "")
    asked = await ask()
    lines.answer = Line(9, PERSON)
    await answer(asked.question_id, "b")
    done = _events(world, asked.question_id)[-1]
    assert (done["item_set_id"], done["kept_person"]) == (5, "")
    lines.held, lines.refused = (OTHER,), frozenset({5})
    assert await per_item.served(ORG, [done]) == []


async def test_an_answer_whose_items_the_question_does_not_carry_leaves_the_question_served(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """Fails when a labelled answer that carries items its question does not moves the row
    onto its line, so that a reader its items refuse, the asking agent among them, loses
    the question: the row keeps its line, the outcome names the answer's set, and that
    reader, a waiting poll, a later poll, a retry of the ask's key and `task.get` alike,
    reads it as answered privately, while a reader the items admit reads it whole."""
    asked = await ask()
    waiting = asyncio.create_task(
        ask(question_id=asked.question_id, to=asked.inbox, wait_seconds=10)
    )
    await asyncio.sleep(0.05)
    lines.answer, lines.refused = Line(9, ""), frozenset({9})
    out = await answer(asked.question_id, "other", text="Pin the image", note="it drifted")
    assert "reads that it was answered privately" in out.next
    row = _row(world, asked.question_id)
    assert (row["item_set_id"], json.loads(row["outcome"])[ANSWER_SET]) == (0, 9)
    assert json.loads(_events(world, asked.question_id)[-1]["patch"]) == {
        "outcome_keys": [*HELD_OUTCOME_KEYS, ANSWER_SET]
    }
    polled = await asyncio.wait_for(waiting, 5)
    assert polled.status == "answered"
    assert polled.answer == QuestionAnswer(answered_privately=True)
    assert "Decide without it" in polled.next
    for again in (await ask(), await ask(question_id=asked.question_id)):
        assert again.question_id == asked.question_id
        assert again.answer == QuestionAnswer(answered_privately=True)
    refused = await per_item.admitted_answers(ORG, [row])
    assert common._payload(row, refused).outcome == {"answered_privately": True}  # type: ignore[arg-type]
    lines.refused = frozenset()
    admitted = await per_item.admitted_answers(ORG, [row])
    assert admitted == {9}
    outcome = common._payload(row, admitted).outcome  # type: ignore[arg-type]
    assert outcome["text"] == "Pin the image" and ANSWER_SET not in outcome
    whole = await ask(question_id=asked.question_id)
    assert whole.answer is not None and whole.answer.text == "Pin the image"


async def test_a_runs_questions_check_their_answers_sets_in_one_read(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `run.get`'s questions check each answer's item set in a read of its own:
    the sets of every answer listed are checked together, and each answer reads as that
    check says."""
    first, second = await ask(), await ask(idempotency_key="second")
    for asked, set_id in ((first, 9), (second, 11)):
        lines.answer = Line(set_id, "")
        await answer(asked.question_id, "b")
    checked: list[set[int]] = []
    refuse = per_item.refused_sets

    async def refused_sets(org: str, found: Any) -> frozenset[int]:
        found = list(found)
        checked.append({int(r["item_set_id"]) for r in found})
        return await refuse(org, found)

    async def for_run(org: str, namespace: str, run_id: str, **_: Any) -> list[Any]:
        return [t for t in world.fake.tasks.values() if t["kind"] == "question"]

    monkeypatch.setattr(per_item, "refused_sets", refused_sets)
    monkeypatch.setattr(questions, "store", _run_store(for_run))
    lines.refused = frozenset({11})
    listed = {q.question_id: q.answer for q in await questions.questions_for_run(ORG, NS, RUN)}
    assert [sets for sets in checked if sets & {9, 11}] == [{9, 11}]
    shown = listed[first.question_id]
    assert shown is not None and shown.label == "Float on latest"
    assert listed[second.question_id] == QuestionAnswer(answered_privately=True)


async def test_an_answer_whose_words_are_blacklisted_is_refused_before_anything_is_stored(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """Fails when an answer kept on its question skips the blacklist that `decision.record`
    runs on a decision's words, or when the check runs after the answer's line stores its
    item set: a dry run is refused alike, and the question stays open."""
    lines.ask = Line(5, "")
    asked = await ask()
    blacklist_guard._cache = blacklist_guard._by_org([_pattern("forbidden plan")])
    for dry_run in (True, False):
        with pytest.raises(HTTPException) as refused:
            await answer(asked.question_id, "a", note="see the forbidden plan", dry_run=dry_run)
        assert refused.value.detail["code"] == "BLACKLISTED"
    assert [c for c in lines.calls if c[0] == "question.answer"] == []
    assert _row(world, asked.question_id)["status"] == "blocked" and world.recorded == []
    out = await answer(asked.question_id, "a", note="see the page")
    assert json.loads(_row(world, asked.question_id)["outcome"])["note"] == "see the page"
    assert out.answer.decision_key == ""


async def test_an_answer_with_no_item_records_its_decision(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    asked = await ask()
    out = await answer(asked.question_id, "a")
    assert len(world.recorded) == 1 and out.answer.decision_key
    assert out.withheld is None and out.applied is None


async def test_a_dry_run_answers_where_the_answer_would_be_kept_and_records_nothing(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    asked = await ask()
    item = ItemRef("acl-team-docs", "docs://plan")
    resolved = Resolved("kept", (item,), PERSON, "derived_from_mirror", kept_in=("team", PERSON))
    label = LabelSet((), (), "person", "person", items=(item,), item_set_id=9, resolved=resolved)
    lines.answer = Line(9, PERSON, label)
    before = dict(_row(world, asked.question_id))
    events = len(world.fake.events)
    out = await answer(asked.question_id, "a", dry_run=True)
    assert out.dry_run and out.answer.choice == "a" and out.answer.decision_key == ""
    assert out.withheld is not None and out.withheld.kept_in is not None
    assert (out.withheld.kept_in.namespace, out.withheld.kept_in.user_id) == ("team", PERSON)
    assert out.withheld.items is None
    assert lines.contexts[-1].dry_run
    assert world.recorded == [] and len(world.fake.events) == events
    assert _row(world, asked.question_id) == before


async def test_an_answer_that_drew_on_no_item_answers_the_kept_line_it_joins(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """Fails when an answer that drew on no item, over a question kept for its answerer,
    answers no `withheld`, or its dry run none: `labels.line_label` describes the line the
    answer joins (`Line.left`) as it does for a task line write, so the dialog shows the
    holder where the answer is kept, and an agent reads it from the answer's own
    `withheld`."""
    lines.ask = Line(5, PERSON)
    lines.left = Withheld(
        reason="derived_from_mirror",
        message=WITHHELD_MESSAGES[("kept", "derived_from_mirror")],
        kept_in=KeptIn(namespace=NS, user_id=PERSON),
    )
    asked = await ask()
    for dry_run in (True, False):
        out = await answer(asked.question_id, "a", dry_run=dry_run)
        assert (out.withheld, out.applied, out.withheld_from_readers) == (lines.left, None, None)
    row = _row(world, asked.question_id)
    assert (row["status"], row["item_set_id"], row["kept_person"]) == ("done", 5, PERSON)
    assert world.recorded == []


# --- reads ----------------------------------------------------------------------------------


def test_the_candidate_filter_leaves_out_the_rows_whose_readers_name_none_of_the_callers() -> None:
    params: dict[str, Any] = {}
    assert rows.per_item_candidates(LeftOut(readers=("a",)), params, prefix=" AND ") == (
        " AND (empty(readers) OR hasAny(readers, {line_readers:Array(String)}))"
    )
    assert params == {"line_readers": ["a"]}
    args: list[Any] = ["acme"]
    assert rows.per_item_candidates_pg(LeftOut((3,), readers=("a",)), args) == (
        "(cardinality(readers) = 0 OR readers && $2::text[]) AND "
        "(item_set_id = 0 OR kept_person <> '' OR NOT (item_set_id = ANY($3::bigint[])))"
    )
    assert args == ["acme", ["a"], [3]]
    assert rows.per_item_candidates(LeftOut(), {}, prefix=" AND ") == ""


def test_a_questions_event_takes_its_rows_line_and_readers() -> None:
    row = {
        "org": ORG,
        "inbox": "questions-team",
        "namespace": "team",
        "task_id": "t",
        "status": "done",
        "kind": "question",
        "item_set_id": 5,
        "kept_person": PERSON,
        "readers": [PERSON, "sub:a"],
    }
    kw: dict[str, Any] = {"from_status": "blocked", "event": "done", "actor": "a", "agent": "b"}
    plain = common._event_row(row, 1, **kw)  # type: ignore[arg-type]
    assert (plain["item_set_id"], plain["kept_person"]) == (5, PERSON)
    assert plain["readers"] == [PERSON, "sub:a"]
    own = common._event_row(row, 1, line=Line(9, OTHER), **kw)  # type: ignore[arg-type]
    assert (own["item_set_id"], own["kept_person"], own["readers"]) == (9, OTHER, [PERSON, "sub:a"])
    task = {**row, "kind": "chore", "readers": []}
    assert "readers" not in common._event_row(task, 1, **kw)  # type: ignore[arg-type]


async def test_a_question_count_folds_its_line_sets_without_the_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused_sets(org: str, found: Any) -> frozenset[int]:
        return frozenset({2}) & {int(r["item_set_id"]) for r in found}

    monkeypatch.setattr(per_item, "refused_sets", refused_sets)
    t0, t1 = datetime(2026, 1, 1), datetime(2026, 1, 2)
    counts = [
        {"run_ns": "team", "rid": "r", "namespace": "team", "line_set": 0, "n": 2, "oldest": t1,
         "oldest_q": ("q2", "questions-team")},
        {"run_ns": "team", "rid": "r", "namespace": "team", "line_set": 1, "n": 1, "oldest": t0,
         "oldest_q": ("q1", "questions-team")},
        {"run_ns": "team", "rid": "r", "namespace": "team", "line_set": 2, "n": 4, "oldest": t0,
         "oldest_q": ("q0", "questions-team")},
    ]  # fmt: skip
    (got,) = await per_item.counted_groups(ORG, counts)  # type: ignore[arg-type]
    assert (got["n"], got["oldest"], got["oldest_q"][0]) == (3, t0, "q1")
    assert "line_set" not in got


async def test_a_task_count_subtracts_the_rows_whose_readers_leave_the_caller_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def labelled_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        asked.append(kw["readers"])
        group = {"inbox": "questions-team", "status": "blocked", "blocked_on": "human"}
        return [{**group, "for_me": 1, "item_set_id": 0, "hidden": 1, "n": 2}]

    async def inbox_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        group = {"inbox": "questions-team", "status": "blocked", "blocked_on": "human"}
        return [{**group, "for_me": 1, "n": 3}]

    monkeypatch.setattr(repo, "inbox_counts", inbox_counts)
    monkeypatch.setattr(repo, "labelled_counts", labelled_counts)
    monkeypatch.setattr(per_item, "identities", lambda: (OTHER,))
    got = await per_item.counts(ORG)
    assert [c["n"] for c in got] == [1] and asked == [(OTHER,)]


async def test_a_question_served_notes_its_item_set_for_the_readers_record(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read serves a labelled question's title and brief, or an answer whole,
    without noting the item set of its line, so the reader's later writes would carry
    none of its items: an open question's row set, a held answer's row set on the poll,
    an answer's own set (`ANSWER_SET`) where it is served, on `task.get`, the poll, a
    retry of the ask's key and a run's questions alike; nothing for an answer read as
    answered privately, and nothing for the answer of a question its reader is left out
    of."""
    lines.ask = Line(5, "")
    labelled = await ask()
    with request_work.collect_served() as served:
        common._payload(_row(world, labelled.question_id))  # type: ignore[arg-type]
    assert served.item_sets == {5}
    await answer(labelled.question_id, "b", note="see the page")
    with request_work.collect_served() as served:
        polled = await ask(question_id=labelled.question_id)
    assert polled.answer is not None and polled.answer.note == "see the page"
    assert served.item_sets == {5}

    lines.ask, lines.answer = NO_LINE, Line(9, "")
    plain = await ask(idempotency_key="plain")
    await answer(plain.question_id, "b", note="drawn from page 2")
    row = _row(world, plain.question_id)
    with request_work.collect_served() as served:
        common._payload(row, frozenset({9}))  # type: ignore[arg-type]
        whole = await ask(question_id=plain.question_id)
        again = await ask(idempotency_key="plain")
    assert whole.answer is not None and again.answer is not None
    assert whole.answer.note == again.answer.note == "drawn from page 2"
    assert served.item_sets == {9}

    lines.refused = frozenset({9})
    with request_work.collect_served() as served:
        assert common._payload(row).outcome == dict(PRIVATE_ANSWER)  # type: ignore[arg-type]
        hidden = await ask(question_id=plain.question_id)
    assert hidden.answer == QuestionAnswer(answered_privately=True)
    assert served.item_sets == set()
    lines.refused = frozenset({5})
    with request_work.collect_served() as served:
        retried = await ask()
    assert retried.answer == QuestionAnswer(answered_privately=True)
    assert served.item_sets == set()

    async def for_run(org: str, namespace: str, run_id: str, **_: Any) -> list[Any]:
        return [_row(world, labelled.question_id), row]

    lines.refused = frozenset()
    monkeypatch.setattr(questions, "store", _run_store(for_run))
    with request_work.collect_served() as served:
        listed = await questions.questions_for_run(ORG, NS, RUN)
    assert [q.answer is not None and q.answer.note for q in listed] == [
        "see the page",
        "drawn from page 2",
    ]
    assert served.item_sets == {5, 9}


# --- loom questions -------------------------------------------------------------------------


async def test_a_question_kept_for_the_caller_says_so_to_its_holder_alone(
    world: World,  # noqa: F811
    lines: SimpleNamespace,
) -> None:
    """Fails when the person a question is kept for is not told, or another reader is: its
    asker is a reader of the question, not its holder."""
    from loom import cli_questions
    from loom.questions import view_of

    lines.ask = Line(5, PERSON)
    asked = await ask()
    row = _row(world, asked.question_id)
    task = common._payload(row).model_dump()  # type: ignore[arg-type]
    assert task["kept_for_you"] is True
    shown = cli_questions.render_question(
        view_of(task), precedents=[], for_me=None, run_ended=False, by_agent=False, repeated=()
    )
    assert shown.count(cli_questions.TEXT["question_kept"]) == 1
    lines.held = ()
    assert common._payload(row).kept_for_you is False  # type: ignore[arg-type]
    lines.ask, lines.held = Line(6, ""), (PERSON,)
    labelled = await ask(idempotency_key="labelled")
    assert common._payload(_row(world, labelled.question_id)).kept_for_you is False  # type: ignore[arg-type]


def test_loom_questions_says_once_where_an_answer_with_items_is_kept() -> None:
    from loom import cli_questions
    from loom.questions import view_of

    brief = {"options": [{"id": "a", "label": "Pin by digest"}]}
    task = {"task_id": "q", "status": "done", "brief": brief}
    private = view_of({**task, "outcome": {"answered_privately": True}})
    assert cli_questions._answer_line(private) == [cli_questions.TEXT["answered_privately"]]
    kept = view_of({**task, "outcome": {"choice": "a", "text": "", "kept_for": PERSON}})
    (said,) = cli_questions._answer_line(kept)
    assert said == "Answer: Pin by digest. Kept in your own scope."
    held = view_of({**task, "outcome": {"choice": "other", "text": "Float", "note": ""}})
    assert cli_questions._answer_line(held) == ["Answer: Float. Kept with the question."]
