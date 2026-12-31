"""`knowledge.source.list` answers each namespace source's held values in `held_now` to a
namespace admin, who alone may list them, from one grouped count for the list, capped one
past a held list's page; any other caller gets null and costs no statement. A mirrored
source gets null, since its held list leaves out what a reader may not read, and a failed
count, or a caller's label scope that fails to load, leaves every one null without failing
the list."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import sources
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items
from server.observability import degradations
from server.observability.budget_shape import budget_shape_var, current_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit.held_items_world import mirrored, source


class Client:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        return self.rows


async def test_one_grouped_statement_counts_every_source_capped() -> None:
    client = Client([{"source_name": "wiki", "n": 201}])
    names = [f"s{n}" for n in range(300)] + ["wiki"]
    counts = await held_items.held_counts(
        "acme",
        "docs",
        names,
        cap=201,
        scope=LabelScope(targets=("docs",)),
        ch=client,  # type: ignore[arg-type]
    )
    assert counts == {"wiki": 201}
    ((sql, params),) = client.statements
    assert "GROUP BY source_name" in sql and "least(count(), {cap:UInt32})" in sql
    assert "state = 'held'" in sql and params["cap"] == 201


async def test_the_list_fills_held_now_and_leaves_a_mirrored_source_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []

    async def counts(org: str, ns: str, names: list[str], *, cap: int, **_: Any) -> dict[str, int]:
        asked.append(sorted(names))
        assert cap == 201
        return {"wiki": 3}

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    found = [source(), source(name="handbook"), mirrored()]
    entries = [_Entry() for _ in found]
    await sources._count_held("acme", "docs", found, entries, admin=_admin)  # type: ignore[arg-type]
    assert [e.sync.held_now for e in entries] == [3, 0, None]
    assert asked == [["handbook", "wiki"]]


async def test_a_caller_who_is_not_an_admin_is_answered_null_and_costs_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller who may not list the held values is answered `held_now`, or when
    its list loads a label scope for the count, sends the count or is priced as the
    `held_labels` shape, though its request holds its store figures back for another read."""

    loads: list[str] = []

    async def judged_scope(org: str, namespace: str) -> LabelScope:
        loads.append(namespace)
        return LabelScope(targets=(namespace,))

    client = Client([{"source_name": "wiki", "n": 3}])
    monkeypatch.setattr(documents_repo, "judged_scope", judged_scope)
    monkeypatch.setattr(held_items, "_default_client", lambda: client)
    entries = [_Entry(), _Entry()]
    degradations.begin()
    token = budget_shape_var.set("")
    try:
        with request_work.bind(request_work.RequestWork()):
            request_work.withhold_store_parts()
            found = [source(), source(name="handbook")]
            await sources._count_held("acme", "docs", found, entries, admin=_not_admin)  # type: ignore[arg-type]
        assert current_budget_shape() == ""
    finally:
        budget_shape_var.reset(token)
    assert [e.sync.held_now for e in entries] == [None, None]
    assert (loads, client.statements, degradations.current()) == ([], [], [])


async def test_a_list_of_mirrored_sources_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        raise AssertionError("no count for a mirrored source")

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    entries = [_Entry()]
    await sources._count_held("acme", "docs", [mirrored()], entries, admin=_admin)  # type: ignore[arg-type]
    assert entries[0].sync.held_now is None


async def test_a_failed_count_leaves_held_now_null_and_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        raise ConnectionError("store down")

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    entries = [_Entry(), _Entry()]
    degradations.begin()
    await sources._count_held("acme", "docs", [source(), mirrored()], entries, admin=_admin)  # type: ignore[arg-type]
    assert [e.sync.held_now for e in entries] == [None, None]
    assert any("held_counts_unread" in n for n in degradations.current())


async def test_a_scope_that_fails_to_load_leaves_held_now_null_and_sends_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count falls back to another scope on a load error, which would count
    the values of documents the caller's labels hide: no count statement is sent."""

    async def judged_scope(*_: Any, **__: Any) -> LabelScope:
        raise ConnectionError("labels unread")

    client = Client([{"source_name": "wiki", "n": 3}])
    monkeypatch.setattr(documents_repo, "judged_scope", judged_scope)
    monkeypatch.setattr(held_items, "_default_client", lambda: client)
    entries = [_Entry()]
    degradations.begin()
    await sources._count_held("acme", "docs", [source()], entries, admin=_admin)  # type: ignore[arg-type]
    assert entries[0].sync.held_now is None
    assert degradations.current() == ["knowledge.source.list: held_counts_unread (ConnectionError)"]
    assert client.statements == []


@pytest.mark.parametrize("held", [True, False], ids=["figures held", "figures kept"])
async def test_a_list_whose_figures_are_held_is_priced_as_the_held_labels_shape(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Fails when a list whose count may read its documents' labels is held to the plain
    list's budget, or when the shape follows anything but the hold of the store figures,
    which is decided before the count and tells nothing the hold hides."""

    async def judged_scope(org: str, namespace: str) -> LabelScope:
        if held:
            request_work.withhold_store_parts()
        return LabelScope(targets=(namespace,))

    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        return {"wiki": 1}

    monkeypatch.setattr(documents_repo, "judged_scope", judged_scope)
    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    token = budget_shape_var.set("")
    try:
        with request_work.bind(request_work.RequestWork()):
            await sources._count_held("acme", "docs", [source()], [_Entry()], admin=_admin)  # type: ignore[arg-type]
        assert current_budget_shape() == ("held_labels" if held else "")
        assert "held_labels" in OP_SHAPE_BUDGETS_P99_MS["knowledge.source.list"]
    finally:
        budget_shape_var.reset(token)


async def _admin() -> bool:
    return True


async def _not_admin() -> bool:
    return False


class _Sync:
    held_now: int | None = None


class _Entry:
    def __init__(self) -> None:
        self.sync = _Sync()
