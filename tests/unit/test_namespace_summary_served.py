"""The served figure of `namespace.summary` and of the Flow summary's namespace rows: a
failed read answers null for the figure alone, and a namespace that served nothing reads
0."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.identity.api.models_namespace_catalog import NamespaceSummaryInput
from server.identity.app import namespace_summary
from server.identity.app.me_routes import _with_served
from server.memory.app import served_reads
from server.memory.store import served
from server.observability import degradations
from tests.unit.ch_fake import identity_answers_nothing, identity_has_time


class _SummaryCH:
    """The three reads of the summary answer rows; the served read is the store's."""

    types: list[tuple[str, int]] = [("semantic", 3)]  # the live rows by memory type

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "loom.entity_edges" in sql:
            return [{"entity": "alice", "degree": 7}]
        return [{"memory_type": kind, "n": n} for kind, n in self.types]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"writes": 2, "recalls": 5, "agents": 1, "last_at": datetime(2026, 9, 15)}


async def _fails(*_: Any, **__: Any) -> Any:
    raise TimeoutError("the statement passed its time limit")


def test_a_failed_served_read_answers_the_summary_with_the_figure_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a served read that raises is raised to the caller, when the summary
    loses one of its other counts over it, or when it answers a number for the figure."""
    monkeypatch.setattr(served, "served_sum", _fails)
    monkeypatch.setattr(served, "served_sums", _fails)
    monkeypatch.setattr(namespace_summary, "get_client", _SummaryCH)
    identity_answers_nothing(monkeypatch)
    identity_has_time(monkeypatch)

    async def read() -> tuple[Any, Any, Any, list[str]]:
        single = await served_reads.served_7d("o", "team")
        grouped = await served_reads.served_7d_by_namespace("o", ["team"])
        out = await namespace_summary.handle_namespace_summary(
            NamespaceSummaryInput(org="o", namespace="team")
        )
        return single, grouped, out, degradations.current()

    single, grouped, out, notes = asyncio.run(read())
    assert single is None and grouped is None
    assert out.served_7d is None
    assert (out.total_memories, out.recent_writes, out.recent_recalls) == (3, 2, 5)
    assert out.distinct_agents == 1 and out.top_entities[0].entity == "alice"
    assert notes == ["served_7d: unread (TimeoutError)"]


def test_the_summary_answers_the_sum_of_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the summary does not answer the store's sum, or reads a window other
    than today and the six days before it in UTC."""
    asked: list[tuple[str, str, date]] = []

    async def served_sum(org: str, namespace: str, since: date) -> int:
        asked.append((org, namespace, since))
        return 6

    monkeypatch.setattr(served, "served_sum", served_sum)
    monkeypatch.setattr(namespace_summary, "get_client", _SummaryCH)
    before = naive_utc_now().date()
    out = asyncio.run(
        namespace_summary.handle_namespace_summary(NamespaceSummaryInput(org="o", namespace="team"))
    )
    assert out.served_7d == 6
    [(org, namespace, since)] = asked
    assert (org, namespace) == ("o", "team")
    # `day > since` keeps seven days: the day the read ran and the six before it.
    assert since in {before - timedelta(days=7), naive_utc_now().date() - timedelta(days=7)}


@pytest.mark.parametrize("explain", [False, True], ids=["lean", "whole"])
def test_the_summary_s_type_names_are_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch, explain: bool
) -> None:
    """The summary counts the namespace's live rows by memory type, over rows of every
    class and with no class of them. Over MCP each type a writer chose is fenced as data,
    in the text block and in `structuredContent`, a name shaped like a fence marker
    inside its block; one of Loom's own type names is served as written, and every count
    is the handler's. The handler's answer, which HTTP sends, holds every name as
    written. Fails when a type a writer chose is served as written over MCP, when one of
    Loom's own is fenced, or when a count changes."""
    from tests.unit.test_untrusted_fence import (
        _MARKED_NAME,
        _OWN_TYPE,
        _WRITER_S_TYPE,
        _count_name,
        _mcp_reply,
    )

    async def served_sum(org: str, namespace: str, since: date) -> int:
        return 6

    class _Typed(_SummaryCH):
        types = [(_WRITER_S_TYPE, 3), (_OWN_TYPE, 2), (_MARKED_NAME, 1)]

    monkeypatch.setattr(served, "served_sum", served_sum)
    monkeypatch.setattr(namespace_summary, "get_client", _Typed)
    out = asyncio.run(
        namespace_summary.handle_namespace_summary(NamespaceSummaryInput(org="o", namespace="team"))
    )
    assert [(t.memory_type, t.n) for t in out.type_counts] == _Typed.types

    shown, noted = _mcp_reply(monkeypatch, "namespace.summary", out, explain=explain)
    for sent in shown:
        assert sent["type_counts"] == [
            {"memory_type": _count_name("memory_type", kind), "n": n} for kind, n in _Typed.types
        ]
        assert (sent["total_memories"], sent["served_7d"]) == (6, 6)
    assert noted


def test_a_failed_grouped_read_nulls_every_namespace_row_of_the_flow_summary() -> None:
    """Fails when a failed read is shown as a count: every row's figure is null."""
    rows = [{"namespace": "team", "writes_7d": 1}, {"namespace": "home", "writes_7d": 0}]
    assert _with_served(rows, None) == [
        {"namespace": "team", "writes_7d": 1, "served_7d": None},
        {"namespace": "home", "writes_7d": 0, "served_7d": None},
    ]


def test_a_namespace_with_no_served_row_reads_zero_not_null() -> None:
    """Fails when a namespace the read answered no row for is shown as not recorded."""
    rows = [{"namespace": "team"}, {"namespace": "home"}]
    assert _with_served(rows, {"team": 6}) == [
        {"namespace": "team", "served_7d": 6},
        {"namespace": "home", "served_7d": 0},
    ]


def test_an_empty_namespace_list_makes_no_statement() -> None:
    """Fails when the grouped read sends a statement for a caller with no namespace."""

    class _Refusing:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            raise AssertionError("no statement is sent for an empty list")

    since = naive_utc_now().date() - timedelta(days=7)
    assert asyncio.run(served.served_sums("o", [], since, ch=_Refusing())) == {}  # type: ignore[arg-type]
