"""A user erasure of the tasks that name a person: every row version of a reminder whose
brief names the user under any of their spellings goes, and so does every version of a
question addressed to them, posted by their token or kept for them, with every event of a
question kept for them; an answer kept for them on another's question is blanked, and the
question stays answered; a reminder or question of others and a task of another kind
stay, and the step runs under the lease the namespace's task erasure holds. The deletes
run as real SQL on clickhouse-local."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import BackendUnavailableError
from server.erasure.app import saga_steps
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store import steps_pg
from server.erasure.store.census import _CENSUS
from server.erasure.store.predicates import (
    ERASED_ANSWER,
    PERSON_EVENT_ROWS,
    PERSON_TASK_ROWS,
    PERSON_TASKS,
    REMINDER_ACCOUNTS,
    TASK_EVENT_PEOPLE,
    label_actors,
)
from server.observability.budget_notifications import writer_lease_name
from server.tasks.domain.questions import KEPT_FOR, PRIVATE_ANSWER, QUESTION_KIND
from server.tasks.domain.reminders import REMINDER_KIND, REMINDER_SUBJECT
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

sql = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NAMED = f"SELECT count() AS n FROM loom.tasks WHERE org = 'o' AND {REMINDER_ACCOUNTS}"
T1, T2, T3, T4 = (f"00000000-0000-0000-0000-00000000000{n}" for n in (1, 2, 3, 4))


def _versions(*rows: str) -> str:
    """Every version in one part, not folded on insert: the test reads each version."""
    return (
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, blocked_on,"
        " title, brief, from_agent, from_subject, version) SETTINGS optimize_on_insert = 0"
        " VALUES " + ", ".join(rows)
    )


def _version(
    task_id: str,
    version: int,
    *,
    accounts: tuple[str, ...],
    kind: str = REMINDER_KIND,
    status: str = "blocked",
    org: str = "o",
) -> str:
    brief = json.dumps({"objective": "Review what waits.", "accounts": list(accounts)})
    return (
        f"('{org}', 'support-reviews', 'support', '{task_id}', '{kind}', '{status}', 'human',"
        f" 'What waits in support', '{brief}', 'namespace_reminder', '{REMINDER_SUBJECT}',"
        f" {version})"
    )


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The leases the step took, each granted."""
    taken: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def holding(name: str, **kwargs: Any) -> AsyncIterator[bool]:
        taken.append((name, kwargs))
        yield True

    monkeypatch.setattr(ledger_steps.leases, "holding", holding)
    return taken


@sql
async def test_a_user_erasure_deletes_reminders_that_name_the_user(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row version that names the account survives: the saga's step folds
    the user's spellings, so a subject written with upper-case letters and a second
    spelling the directory ties to the user both match the lower-cased brief."""
    ch = KeptCH(
        tmp_path,
        ddl("tasks"),
        _versions(
            # Names erin under her subject: the posted version and the cancelled one go.
            _version(T1, 1, accounts=("alice@example.com", "erin@example.com")),
            _version(T1, 2, accounts=("alice@example.com", "erin@example.com"), status="cancelled"),
            # Names erin under her second spelling.
            _version(T2, 1, accounts=("erin.jones",)),
            # Names others only.
            _version(T3, 1, accounts=("alice@example.com",)),
        ),
    )

    async def spellings(org: str, user_id: str) -> list[str]:
        assert (org, user_id) == ("o", "Erin@Example.com")
        return ["Erin@Example.com", "Erin.Jones"]

    async def holders(org: str, names: list[str], ch: Any) -> dict[str, set[str]]:
        return {name: {"erin.jones"} for name in names}  # one account holds each spelling

    monkeypatch.setattr("server.auth.aliases.spellings", spellings)
    monkeypatch.setattr(saga_steps.alias_rows, "holders_of", holders)
    monkeypatch.setattr("server.erasure.store.mutations._default_client", lambda: ch)
    monkeypatch.setattr(ledger_steps, "_default_client", lambda: ch)
    erin = {"spellings": ["erin.jones", "erin@example.com"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 3

    await saga_steps._step_delete_person_tasks_by_user("o", "Erin@Example.com")

    assert (await ch.query_one(NAMED, erin))["n"] == 0
    rows = await ch.query_all("SELECT toString(task_id) AS id, version FROM loom.tasks")
    assert [(r["id"], r["version"]) for r in rows] == [(T3, 1)]
    assert [name for name, _ in held] == [writer_lease_name("o")]


@sql
async def test_a_reminder_that_names_others_is_kept(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]]
) -> None:
    """Fails when the step deletes by kind alone, by a substring of an account, by a
    name anywhere in the brief, or in another organization."""
    ch = KeptCH(
        tmp_path,
        ddl("tasks"),
        _versions(
            _version(T1, 1, accounts=("alice@example.com",)),
            # An account that only contains the spelling.
            _version(T2, 1, accounts=("erin@example.com.au",)),
            # A task of another kind whose brief lists the user is not a reminder.
            _version(T3, 1, accounts=("erin@example.com",), kind="review"),
            # Another organization's reminder that names the same spelling.
            _version(T4, 1, accounts=("erin@example.com",), org="other"),
        ),
    )
    assert await ledger_steps.delete_person_tasks_by_user("o", ["erin@example.com"], ch=ch) == 0
    rows = await ch.query_all("SELECT toString(task_id) AS id FROM loom.tasks ORDER BY id")
    assert [r["id"] for r in rows] == [T1, T2, T3, T4]
    # An organization with no reminder task: the step counts zero and runs no mutation.
    empty = KeptCH(tmp_path / "empty", ddl("tasks"))
    assert await ledger_steps.delete_person_tasks_by_user("o", ["erin"], ch=empty) == 0


async def test_the_step_holds_the_tasks_writer_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the user step and the namespace step take different leases, or when
    the step deletes while the lease is not held: a task write in flight would land
    behind the mutation."""
    leases: list[tuple[str, dict[str, Any]]] = []
    granted = True

    @asynccontextmanager
    async def holding(name: str, **kwargs: Any) -> AsyncIterator[bool]:
        leases.append((name, kwargs))
        yield granted

    monkeypatch.setattr(ledger_steps.leases, "holding", holding)
    delete = AsyncMock(return_value=2)
    blank = AsyncMock(return_value=4)
    scrub = AsyncMock(return_value=1)
    monkeypatch.setattr(ledger_steps, "delete_scoped", delete)
    monkeypatch.setattr(ledger_steps, "blank_kept_answers", blank)
    monkeypatch.setattr(ledger_steps, "scrub_kept_lines", scrub)
    monkeypatch.setattr(ledger_steps, "_delete_many", AsyncMock(return_value=0))
    ch = SimpleNamespace()

    assert await ledger_steps.delete_person_tasks_by_user("o", ["b", "a", "b"], ch=ch) == 7
    await ledger_steps.delete_tasks_by_namespace("o", "support", ch=ch)
    user, namespace = leases
    assert user == namespace
    assert user[0] == writer_lease_name("o") and user[1]["wait_s"] == 30
    # One mutation by predicate, then one blank of the answers kept for the user, each
    # with the spellings sorted so a rerun finds its own.
    delete.assert_awaited_once_with(
        "loom.tasks",
        org="o",
        scope_where=PERSON_TASKS,
        params={"spellings": ["a", "b"], "label_actors": label_actors(["a", "b"])},
        ch=ch,
    )
    blank.assert_awaited_once_with("o", ["a", "b"], ch)
    # Then the lines kept for the user on other tasks, under the same lease.
    scrub.assert_awaited_once_with(("loom.tasks",), "o", ["b", "a", "b"], ch)

    granted = False
    for step in (delete, blank, scrub):
        step.reset_mock()
    with pytest.raises(BackendUnavailableError, match="not settled"):
        await ledger_steps.delete_person_tasks_by_user("o", ["a"], ch=ch)
    for step in (delete, blank, scrub):
        step.assert_not_awaited()


def test_the_census_counts_what_the_step_deletes() -> None:
    """Fails when the user census of `loom.tasks` and the step read different
    predicates, or the step is not the row's owner in the user scope: the census counts the
    tasks the step deletes and the lines kept for the user it blanks."""
    (row,) = [s for s in _CENSUS if s.table == "loom.tasks"]
    assert row.user_pred is PERSON_TASK_ROWS
    assert (row.owner("namespace"), row.owner("user_id")) == (
        "tasks.delete",
        "tasks.person_delete",
    )
    # One step of the user saga, after the stewardship scrub, which reads the user's
    # spellings too; the namespace saga has none, since `tasks.delete` takes every task
    # there.
    user = [name for name, _ in saga_steps.USER_STEPS]
    assert user.count("tasks.person_delete") == 1
    assert user.index("tasks.person_delete") > user.index("stewardship.scrub")
    assert "tasks.person_delete" not in {name for name, _ in saga_steps.NAMESPACE_STEPS}


def _question(
    task_id: str,
    version: int,
    *,
    addressed_to: str,
    poster: str,
    status: str = "blocked",
) -> str:
    brief = json.dumps(
        {
            "v": 1,
            "question": "Which retry policy?",
            "run_id": "r1",
            "run_namespace": "support",
            "addressed_to": addressed_to,
        }
    )
    return (
        f"('o', 'questions-support', 'support', '{task_id}', '{QUESTION_KIND}', '{status}',"
        f" 'human', 'Which retry policy?', '{brief}', 'agent-1', '{poster}', {version})"
    )


@sql
async def test_a_user_erasure_deletes_the_questions_that_name_the_user(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]]
) -> None:
    """Fails when a version of a question addressed to the user, or one their token posted
    under another case, survives, or when a question of someone else goes: the predicate
    reads the computed `q_addressed_to` and the poster's subject case-folded."""
    ch = KeptCH(
        tmp_path,
        ddl("tasks"),
        _versions(
            # Addressed to erin: the open version and the answered one go.
            _question(T1, 1, addressed_to="human:erin@example.com", poster="sa:factory"),
            _question(
                T1, 2, addressed_to="human:erin@example.com", poster="sa:factory", status="done"
            ),
            # Posted by erin's token, spelled with capitals; addressed to nobody.
            _question(T2, 1, addressed_to="", poster="Erin@Example.com"),
            # Someone else's.
            _question(T3, 1, addressed_to="human:alice@example.com", poster="alice@example.com"),
            # Another kind whose brief names erin as its addressee.
            _version(T4, 1, accounts=("alice@example.com",), kind="review"),
        ),
    )
    named = f"SELECT count() AS n FROM loom.tasks WHERE org = 'o' AND {PERSON_TASKS}"
    erin = ["erin@example.com"]
    params = {"spellings": erin, "label_actors": label_actors(erin)}
    assert (await ch.query_one(named, params))["n"] == 3

    assert await ledger_steps.delete_person_tasks_by_user("o", erin, ch=ch) == 3

    assert (await ch.query_one(named, params))["n"] == 0
    rows = await ch.query_all("SELECT toString(task_id) AS id FROM loom.tasks ORDER BY id")
    assert [r["id"] for r in rows] == [T3, T4]


def _kept_question(task_id: str, version: int, *, poster: str, readers: list[str]) -> str:
    """A question kept for its person and asked by their personal agent's token: addressed
    to no one, posted under the agent's subject, its person named only in `readers`."""
    return (
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, blocked_on,"
        " title, brief, from_agent, from_subject, item_set_id, kept_person, readers, version)"
        f" VALUES ('o', 'questions-support', 'support', '{task_id}', '{QUESTION_KIND}',"
        " 'blocked', 'human', 'Which retry policy?', '{\"v\": 1, \"addressed_to\": \"\"}',"
        f" 'agent-1', '{poster}', 5, '{readers[0]}', {readers}, {version})"
    )


@sql
async def test_a_user_erasure_deletes_the_questions_kept_for_the_user(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]]
) -> None:
    """Fails when a question kept for the user survives because their personal agent's
    token asked it, so neither its addressee nor its poster names them, or when one kept
    for someone else goes: the predicate reads the people its readers name, as the
    Postgres step does."""
    erin_reads = ["erin@example.com", "sub:agent-erin"]
    ch = KeptCH(
        tmp_path,
        ddl("tasks"),
        _kept_question(T1, 1, poster="agent-erin", readers=erin_reads),
        _kept_question(T2, 1, poster="agent-alice", readers=["alice@example.com", "sub:x"]),
    )
    named = f"SELECT count() AS n FROM loom.tasks WHERE org = 'o' AND {PERSON_TASKS}"
    erin = ["erin@example.com"]
    params = {"spellings": erin, "label_actors": label_actors(erin)}
    assert (await ch.query_one(named, params))["n"] == 1

    assert await ledger_steps.delete_person_tasks_by_user("o", erin, ch=ch) == 1

    rows = await ch.query_all("SELECT toString(task_id) AS id FROM loom.tasks ORDER BY id")
    assert [r["id"] for r in rows] == [T2]


def test_the_postgres_step_matches_a_question_kept_for_the_user() -> None:
    """Fails when the Postgres step misses a question whose readers name the user, or
    matches one whose readers name only others."""
    names = steps_pg.names_the_user(["erin@example.com"])
    kept = {
        "kind": QUESTION_KIND,
        "brief": json.dumps({"v": 1, "addressed_to": ""}),
        "from_subject": "agent-erin",
        "readers": ["erin@example.com", "sub:agent-erin"],
        "outcome": "{}",
    }
    assert names(kept)
    assert not names({**kept, "readers": ["alice@example.com", "sub:agent-erin"]})


def _answered(task_id: str, version: int, *, kept_for: str) -> str:
    """A question of someone else's, open at version 1 and answered at `version` with an
    answer kept for `kept_for`, which only the answered version names."""
    brief = json.dumps({"v": 1, "addressed_to": "human:alice@example.com"})
    outcome = json.dumps({"choice": "other", "text": "Retry twice.", KEPT_FOR: kept_for})
    columns = (
        "org, inbox, namespace, task_id, kind, status, blocked_on, title, brief, from_agent,"
        " from_subject, outcome, version"
    )
    head = f"'o', 'questions-support', 'support', '{task_id}', '{QUESTION_KIND}'"
    return (
        f"INSERT INTO loom.tasks ({columns}) SETTINGS optimize_on_insert = 0 VALUES"
        f" ({head}, 'blocked', 'human', 'Which retry policy?', '{brief}', 'agent-1',"
        " 'alice@example.com', '{}', 1),"
        f" ({head}, 'done', '', 'Which retry policy?', '{brief}', 'agent-1',"
        f" 'alice@example.com', '{outcome}', {version})"
    )


@sql
async def test_a_user_erasure_blanks_an_answer_kept_for_the_user_and_keeps_its_question(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]]
) -> None:
    """Fails when an answer kept for the user survives because neither its question's
    addressee, its poster nor its readers name them, or when the step deletes the asker's
    question instead of blanking the answer in place: every version stays, the answered
    one reads as answered privately with no word or identity of the user. An answer kept
    for someone else stays, and the census counts the user's answer before the step, none
    after it, and none stored after the erasure was recorded."""
    ch = KeptCH(
        tmp_path,
        ddl("tasks"),
        _answered(T1, 2, kept_for="Erin@Example.com"),
        _answered(T2, 2, kept_for="bob@example.com"),
    )
    census = f"SELECT count() AS n FROM loom.tasks WHERE org = 'o' AND {PERSON_TASK_ROWS}"
    erin = ["erin@example.com"]
    params = {
        "spellings": erin,
        "label_actors": label_actors(erin),
        "recorded_at": datetime(2099, 1, 1),
    }
    assert (await ch.query_one(census, params))["n"] == 1
    before = {**params, "recorded_at": datetime(2000, 1, 1)}
    assert (await ch.query_one(census, before))["n"] == 0

    assert await ledger_steps.delete_person_tasks_by_user("o", erin, ch=ch) == 1

    assert (await ch.query_one(census, params))["n"] == 0
    rows = await ch.query_all(
        "SELECT toString(task_id) AS id, version, status, outcome FROM loom.tasks"
        " ORDER BY id, version"
    )
    kept = json.dumps({"choice": "other", "text": "Retry twice.", KEPT_FOR: "bob@example.com"})
    assert [(r["id"], r["version"], r["status"], r["outcome"]) for r in rows] == [
        (T1, 1, "blocked", "{}"),
        (T1, 2, "done", ERASED_ANSWER),
        (T2, 1, "blocked", "{}"),
        (T2, 2, "done", kept),
    ]
    assert json.loads(ERASED_ANSWER) == dict(PRIVATE_ANSWER)
    # A rerun finds nothing and changes nothing.
    assert await ledger_steps.delete_person_tasks_by_user("o", erin, ch=ch) == 0


def test_the_postgres_step_blanks_an_answer_kept_for_the_user_and_keeps_its_question() -> None:
    """Fails when the Postgres step deletes a question whose answer is kept for the user,
    misses such an answer kept under another case, or matches one kept for someone else."""
    names = steps_pg.names_the_user(["erin@example.com"])
    kept = steps_pg.answer_kept_for(["erin@example.com"])
    answered = {
        "kind": QUESTION_KIND,
        "brief": json.dumps({"v": 1, "addressed_to": "human:alice@example.com"}),
        "from_subject": "alice@example.com",
        "readers": [],
        "outcome": json.dumps({"choice": "other", KEPT_FOR: "Erin@Example.com"}),
    }
    assert kept(answered) and not names(answered)
    assert not kept({**answered, "outcome": json.dumps({KEPT_FOR: "bob@example.com"})})
    assert not kept({**answered, "outcome": "{}"})
    assert not kept({**answered, "kind": REMINDER_KIND})


def _event(seq: int, *, user_id: str, readers: list[str]) -> str:
    return (
        "INSERT INTO loom.task_events (org, inbox, namespace, task_id, seq, event, user_id,"
        f" readers) VALUES ('o', 'questions-support', 'support', '{T1}', {seq}, 'created',"
        f" '{user_id}', {readers})"
    )


@sql
async def test_a_user_erasure_deletes_the_events_of_the_questions_kept_for_the_user(
    tmp_path: Path, held: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an event of a question kept for the user outlives the question, since
    its readers name them whoever logged it, or when the events of a question kept for
    someone else go. The census counts what the step deletes."""
    ch = KeptCH(
        tmp_path,
        ddl("task_events"),
        # Logged by erin's personal agent, for her: goes by its readers.
        _event(1, user_id="-", readers=["erin@example.com", "sub:agent-erin"]),
        # Logged by erin's own call: goes by its user.
        _event(2, user_id="Erin@Example.com", readers=[]),
        # Kept for someone else, and a plain event of another user: stay.
        _event(3, user_id="-", readers=["alice@example.com", "sub:agent-erin"]),
        _event(4, user_id="alice@example.com", readers=[]),
    )

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id]

    monkeypatch.setattr("server.auth.aliases.spellings", spellings)
    monkeypatch.setattr("server.erasure.store.mutations._default_client", lambda: ch)
    named = f"SELECT count() AS n FROM loom.task_events WHERE org = 'o' AND {TASK_EVENT_PEOPLE}"
    params = {"uid": "Erin@Example.com", "spellings": ["erin@example.com"]}
    assert (await ch.query_one(named, params))["n"] == 2

    assert await saga_steps._step_delete_task_events_by_user("o", "Erin@Example.com") == 2

    rows = await ch.query_all("SELECT seq FROM loom.task_events ORDER BY seq")
    assert [r["seq"] for r in rows] == [3, 4]
    (row,) = [s for s in _CENSUS if s.table == "loom.task_events"]
    assert row.user_pred is PERSON_EVENT_ROWS and row.owner("user_id") == "tasks.delete"
    assert TASK_EVENT_PEOPLE in PERSON_EVENT_ROWS
    assert [name for name, _ in held] == [writer_lease_name("o")]
