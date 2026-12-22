"""The evidence pack's read summary over a fake ClickHouse: the scope `audit.reads` reads,
one statement per calendar month of the window, its streamed groups handed on in pages
with numeric counts, no statement open at the probe, the private store only for a scope
that reads it, and an estimate that counts each person's groups apart."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.naming import reserved_name_sql
from server.insights.app import compliance_sections as sections
from server.insights.domain.compliance import Window
from server.insights.store import receipts
from server.insights.store.receipts import ReadsScope

SCOPE = ReadsScope(" AND namespace IN {ns_list:Array(String)}", {"ns_list": ["team"]})
JAN_20 = datetime(2026, 1, 20, tzinfo=UTC)
FEB_1 = datetime(2026, 2, 1, tzinfo=UTC)
FEB_10 = datetime(2026, 2, 10, tzinfo=UTC)


def _group(day: str, person: str) -> dict[str, Any]:
    return {
        "day": day,
        "namespace": "team",
        "operation": "memory.get",
        "bot": "",
        "leg": "direct",
        "person": person,
        "receipts": 3,
        "requests": 2,
    }


_COUNTS = ("receipts", "requests")  # UInt64 columns


class FakeCH:
    """Each month's groups by the month's first day, streamed back in uneven chunks, with
    UInt64 values quoted as ClickHouse quotes them unless the statement says not to."""

    def __init__(self, groups: dict[datetime, list[dict[str, Any]]]) -> None:
        self.groups = groups
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.settings: list[dict[str, Any]] = []
        self.open = 0  # responses not yet given back

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: dict[str, Any], *, settings: dict[str, Any] | None = None
    ):
        self.statements.append((sql, params))
        self.settings.append(settings or {})
        quoted = (settings or {}).get("output_format_json_quote_64bit_integers", 1)
        lo = params["lo"]
        month = datetime(lo.year, lo.month, 1, tzinfo=UTC)
        rows = [
            {k: str(v) if quoted and k in _COUNTS else v for k, v in g.items()}
            for g in self.groups.get(month, [])
        ]
        body = b"".join(json.dumps(g).encode() + b"\n" for g in rows)

        async def chunks():
            for i in range(0, len(body), 37):
                yield body[i : i + 37]

        self.open += 1
        try:
            yield chunks()
        finally:
            self.open -= 1

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.statements.append((sql, params))
        return {"n": 4}


async def _pages(ch: FakeCH, scope: ReadsScope, limit: int) -> list[list[dict[str, Any]]]:
    return [
        page
        async for page in receipts.summary_page(
            "acme", scope, since=JAN_20, until=FEB_10, ch=ch, limit=limit
        )
    ]


async def test_one_statement_a_month_each_paged_as_it_streams() -> None:
    jan = [_group(f"2026-01-{d}", "ana@example.com") for d in range(20, 25)]
    feb = [_group("2026-02-03", "bo@example.com")]
    ch = FakeCH({datetime(2026, 1, 1, tzinfo=UTC): jan, FEB_1: feb})
    pages = await _pages(ch, SCOPE, limit=2)
    assert [len(p) for p in pages] == [2, 2, 1, 1]
    assert [g for p in pages for g in p] == [*jan, *feb]
    # Two months: two statements, each bounded to its month clamped to the window.
    assert [(p["lo"], p["hi"]) for _, p in ch.statements] == [(JAN_20, FEB_1), (FEB_1, FEB_10)]
    for sql, params in ch.statements:
        assert SCOPE.where in sql and params["ns_list"] == ["team"] and params["org"] == "acme"
        assert sql.endswith("FORMAT JSONEachRow")
        assert "GROUP BY day, namespace, operation, bot, leg, person" in sql
    # Counts are numbers, as in the rows file, and a month streams with no time limit,
    # read-only, so ClickHouse stops a month's statement whose stream the pack closed.
    assert all(isinstance(g["receipts"], int) for p in pages for g in p)
    for settings in ch.settings:
        assert settings["max_execution_time"] == 0
        assert settings["output_format_json_quote_64bit_integers"] == 0
        assert settings["readonly"] == 2


async def test_a_summary_closed_mid_month_gives_its_response_back_at_once() -> None:
    jan = [_group(f"2026-01-{d}", "ana@example.com") for d in range(20, 25)]
    ch = FakeCH({datetime(2026, 1, 1, tzinfo=UTC): jan})
    pages = receipts.summary_page("acme", SCOPE, since=JAN_20, until=FEB_10, ch=ch, limit=2)
    assert len(await anext(pages)) == 2 and ch.open == 1
    await pages.aclose()
    assert ch.open == 0


async def test_the_section_closes_the_summary_it_reads(monkeypatch) -> None:
    """A pack cut inside the summary closes the summary's read with the section's, not when
    the read is collected."""
    closed: list[bool] = []

    async def summary_page(*args: Any, **kwargs: Any):
        try:
            yield [_group("2026-01-21", "ana")]
            yield [_group("2026-01-22", "ana")]
        finally:
            closed.append(True)

    async def reads_scope(org: str, namespace: str | None, auth: Any) -> ReadsScope:
        return SCOPE

    monkeypatch.setattr(sections, "reads_scope", reads_scope)
    monkeypatch.setattr(sections, "current_auth", lambda: None)
    monkeypatch.setattr(sections, "get_client", lambda: None)
    monkeypatch.setattr(sections.receipts, "summary_page", summary_page)
    pages = sections.READERS["reads_summary"].pages("acme", Window(JAN_20, FEB_10))
    assert await anext(pages) == [] and await anext(pages) == [_group("2026-01-21", "ana")]
    await pages.aclose()
    assert closed == [True]


async def test_the_private_store_joins_only_a_scope_that_reads_it() -> None:
    ch = FakeCH({})
    await _pages(ch, SCOPE, limit=2)
    assert all(receipts.TABLES["private"] not in sql for sql, _ in ch.statements)
    assert all("UNION ALL" not in sql for sql, _ in ch.statements)
    ch = FakeCH({})
    await _pages(ch, ReadsScope(SCOPE.where, SCOPE.params, private=True), limit=2)
    for sql, _ in ch.statements:
        assert receipts.TABLES["private"] in sql and " UNION ALL " in sql
        assert f"{reserved_name_sql('namespace')} OR (1 = 1{SCOPE.where})" in sql


async def test_the_estimate_counts_each_persons_groups() -> None:
    ch = FakeCH({})
    n = await receipts.summary_estimate("acme", SCOPE, since=JAN_20, until=FEB_10, ch=ch)
    assert n == 4
    sql, params = ch.statements[0]
    assert "uniqExact((toDate(ts, 'UTC'), namespace, operation, bot, leg, person))" in sql
    assert SCOPE.where in sql and (params["lo"], params["hi"]) == (JAN_20, FEB_10)


async def test_the_section_reads_the_scope_audit_reads_reads(monkeypatch) -> None:
    """The summary is scoped by `reads_scope`, never by the audit log's org-wide scope,
    whose list holds the namespaces a member only views."""
    ch = FakeCH({datetime(2026, 1, 1, tzinfo=UTC): [{**_group("2026-01-21", "ana"), "x": 1}]})
    asked: list[tuple[str, str | None]] = []

    async def reads_scope(org: str, namespace: str | None, auth: Any) -> ReadsScope:
        asked.append((org, namespace))
        return SCOPE

    async def org_wide_scope(org: str) -> Any:
        raise AssertionError("the summary read the audit log's scope")

    monkeypatch.setattr(sections, "reads_scope", reads_scope)
    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(sections, "current_auth", lambda: None)
    monkeypatch.setattr(sections, "get_client", lambda: ch)
    window = Window(JAN_20.replace(microsecond=250000), FEB_10)
    reader = sections.READERS["reads_summary"]
    pages = reader.pages("acme", window)
    # The probe's page resolves the scope and opens no statement, so none is held open
    # while the files before this one stream.
    assert await anext(pages) == [] and ch.statements == []
    rest = [page async for page in pages]
    assert asked == [("acme", None)]
    # Projected: a key the allowlist does not name is dropped.
    assert rest == [[_group("2026-01-21", "ana")]]
    # A receipt holds whole seconds: the bound is rounded up, keeping the same rows.
    assert ch.statements[0][1]["lo"] == datetime(2026, 1, 20, 0, 0, 1, tzinfo=UTC)
    assert await reader.estimate("acme", window) == 4 * sections.ROW_BYTES["reads_summary"]


async def test_a_scope_with_no_namespace_gives_one_empty_page(monkeypatch) -> None:
    async def no_scope(org: str, namespace: str | None, auth: Any) -> None:
        return None

    monkeypatch.setattr(sections, "reads_scope", no_scope)
    monkeypatch.setattr(sections, "current_auth", lambda: None)
    reader = sections.READERS["reads_summary"]
    pages = [page async for page in reader.pages("acme", Window(JAN_20, FEB_10))]
    assert pages == [[]]
    assert await reader.estimate("acme", Window(JAN_20, FEB_10)) == 0


@pytest.mark.parametrize(
    ("since", "until", "cuts"),
    [
        (JAN_20, FEB_10, [(JAN_20, FEB_1), (FEB_1, FEB_10)]),
        (JAN_20, FEB_1, [(JAN_20, FEB_1)]),
        (
            datetime(2025, 12, 31, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            [
                (datetime(2025, 12, 31, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
                (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)),
            ],
        ),
    ],
    ids=["two months", "to a month's end", "across a year"],
)
def test_a_window_is_cut_at_each_months_start(since, until, cuts) -> None:
    assert receipts.months(since, until) == cuts
