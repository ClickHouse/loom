"""A user erasure of the task and run lines kept for the user: the step that owns each line
table in the user scope blanks the texts a line kept for one of the user's spellings
covers, and its holder, and the row stays with its state; a line kept for another person,
a labelled line and a row with no line stay as they were. The census of each table counts
those lines stored up to the second the erasure was recorded in, until the step ran. The
statements run as real SQL on clickhouse-local."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope
from server.erasure.app import saga_steps
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store.census import _CENSUS
from server.erasure.store.predicates import KEPT_LINE, label_actors
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

sql = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ERIN = ("erin.jones", "erin@example.com")
LINE_TABLES = tuple(sorted(label_scope.LINE_TABLES))
# Each line table's row of one line: its key, its texts, and its line.
_ROWS = {
    "loom.tasks": (
        "org, inbox, namespace, task_id, kind, status, title, from_agent, version",
        "'o', 'support', 'support', generateUUIDv4(), 'review', 'done', 'Triage', 'a', {n}",
        ("reason", "outcome"),
    ),
    "loom.task_events": (
        "org, inbox, namespace, task_id, seq, event",
        "'o', 'support', 'support', generateUUIDv4(), {n}, 'completed'",
        ("reason", "note", "patch"),
    ),
    "loom.agent_runs": (
        "org, namespace, agent, run_id, goal",
        "'o', 'support', 'a', 'run-{n}', 'Fix the import'",
        ("final_response", "summary"),
    ),
    "loom.run_state": (
        "org, namespace, agent, run_id",
        "'o', 'support', 'a', 'run-{n}'",
        ("doing", "last_action"),
    ),
    "loom.run_checks": (
        "org, namespace, agent, run_id, check_id, name, result, ran_at",
        "'o', 'support', 'a', 'run-{n}', 'c', 'pytest', 'pass', now64(3)",
        ("command", "summary"),
    ),
    "loom.run_intents": (
        "org, repo_id, path, namespace, run_id, source, kind, actor",
        "'o', 'repo', 'src/app.py', 'support', 'run-{n}', 'agent', 'file', 'process:ci'",
        ("summary",),
    ),
}
# The lines each table holds, by row: kept for erin under each spelling, kept for alice,
# labelled, and none.
_LINES = ((7, ERIN[0]), (8, ERIN[1]), (9, "alice@example.com"), (10, ""), (0, ""))


def _insert(table: str) -> str:
    cols, values, texts = _ROWS[table]
    rows = ", ".join(
        f"({values.format(n=n)}, {', '.join(['$$secret$$'] * len(texts))}, {set_id}, '{held}')"
        for n, (set_id, held) in enumerate(_LINES)
    )
    return (
        f"INSERT INTO {table} ({cols}, {', '.join(texts)}, item_set_id, kept_person) VALUES {rows}"
    )


def _user_params(recorded_at: datetime = datetime(2099, 1, 1)) -> dict[str, Any]:
    """What a user census of erin binds, as `predicates.user_params` does, the erasure
    recorded at `recorded_at`: by default after every row."""
    spellings = sorted(ERIN)
    return {
        "org": "o",
        "uid": "erin-id",
        "spellings": spellings,
        "label_actors": label_actors(spellings),
        "recorded_at": recorded_at,
    }


def test_each_line_table_names_the_texts_a_user_erasure_blanks() -> None:
    """Fails when a table that carries a line has no texts for the scrub to blank, or the
    scrub names a table that carries none."""
    assert set(ledger_steps._KEPT_LINE_TEXTS) == label_scope.LINE_TABLES


@sql
async def test_the_scrub_blanks_each_line_kept_for_the_user_and_the_census_counts_it(
    tmp_path: Path,
) -> None:
    """Fails when a line kept for the user under either spelling keeps a text or its
    holder, when another person's line, a labelled line or a row with no line changes, or
    when a table's user census does not count the kept lines before the scrub and none
    after it, or counts those stored after the erasure was recorded: a person who keeps
    working stores more behind the step, and those are not the erasure's."""
    ch = KeptCH(tmp_path, *(ddl(t.removeprefix("loom.")) for t in LINE_TABLES))
    for table in LINE_TABLES:
        await ch.execute(_insert(table))
    census = {s.table: s.predicate("user_id") for s in _CENSUS if s.table in LINE_TABLES}

    async def counted(table: str, recorded_at: datetime = datetime(2099, 1, 1)) -> int:
        row = await ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {census[table]}",
            _user_params(recorded_at),
        )
        return int(row["n"])

    assert {t: await counted(t) for t in LINE_TABLES} == dict.fromkeys(LINE_TABLES, 2)
    before = datetime(2000, 1, 1)
    assert {t: await counted(t, before) for t in LINE_TABLES} == dict.fromkeys(LINE_TABLES, 0)

    assert await ledger_steps.scrub_kept_lines(LINE_TABLES, "o", ERIN, ch) == 12

    assert {t: await counted(t) for t in LINE_TABLES} == dict.fromkeys(LINE_TABLES, 0)
    for table in LINE_TABLES:
        texts = _ROWS[table][2]
        rows = await ch.query_all(
            f"SELECT {', '.join(texts)}, item_set_id, kept_person FROM {table} "
            f"ORDER BY item_set_id, {texts[0]}"
        )
        blank = {"outcome": "{}", "patch": "{}"}
        got = [(tuple(r[c] for c in texts), r["item_set_id"], r["kept_person"]) for r in rows]
        erased = (tuple(blank.get(c, "") for c in texts), 0, "")
        kept = tuple("secret" for _ in texts)
        assert got == [
            erased,
            erased,
            (kept, 0, ""),
            (kept, 9, "alice@example.com"),
            (kept, 10, ""),
        ], table
    # A rerun finds nothing and changes nothing.
    assert await ledger_steps.scrub_kept_lines(LINE_TABLES, "o", ERIN, ch) == 0


async def test_the_step_that_owns_each_line_table_blanks_its_kept_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a line table's user census does not count the lines kept for the user,
    or when the step that owns the table in the user scope, run for its user, does not
    blank them under each of the user's spellings: the census would then
    fail every resumed saga, or pass with the text stored."""

    @asynccontextmanager
    async def holding(name: str, **kwargs: Any) -> AsyncIterator[bool]:
        yield True

    async def spellings(org: str, user_id: str) -> list[str]:
        assert (org, user_id) == ("o", "Erin.Jones")
        return [user_id, "Erin@Example.com"]

    async def holders(org: str, names: list[str], ch: Any) -> dict[str, set[str]]:
        return {name: {"erin.jones"} for name in names}  # one account holds each spelling

    scrubbed: dict[str, tuple[str, ...]] = {}

    def scrub(step: str) -> Any:
        async def run(tables: tuple[str, ...], org: str, names: list[str], ch: Any) -> int:
            assert org == "o" and sorted(names) == sorted(ERIN)
            scrubbed[step] = scrubbed.get(step, ()) + tuple(tables)
            return 0

        return run

    monkeypatch.setattr(ledger_steps.leases, "holding", holding)
    monkeypatch.setattr("server.auth.aliases.spellings", spellings)
    monkeypatch.setattr(saga_steps.alias_rows, "holders_of", holders)
    for name in ("delete_scoped", "_delete_many", "_delete_run_claims"):
        monkeypatch.setattr(ledger_steps, name, AsyncMock(return_value=0))
    # The person tasks step blanks the answers kept for the user beside their lines.
    monkeypatch.setattr(ledger_steps, "blank_kept_answers", AsyncMock(return_value=0))
    owners = {
        s.table: s.owner("user_id") or ""
        for s in _CENSUS
        if s.table in LINE_TABLES and KEPT_LINE in (s.user_pred or "")
    }
    assert set(owners) == set(LINE_TABLES)
    steps = dict(saga_steps.USER_STEPS)
    for step in sorted(set(owners.values())):
        monkeypatch.setattr(ledger_steps, "scrub_kept_lines", scrub(step))
        await steps[step]("o", "Erin.Jones")
    assert {t: step for step, tables in scrubbed.items() for t in tables} == owners
