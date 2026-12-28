"""Document sets of `insights.query` as the analyst user reads them, on the test's own
ClickHouse: a set at its full size reaches the statement in each form, a categorisation
counts each member once in each form, and the probe of the forms reads its one-row set in
the reserved scope.

Each set's resolution is stubbed with fixed members, encoded as the call's form sends
them, so what runs is the statement `insights.query` builds and sends, as the analyst."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis as app
from server.insights.domain import analysis as boundary
from server.insights.domain.report import parse
from server.insights.store import analysis as store
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.api.models_query import MAX_LIST_BYTES
from server.knowledge.app import doc_set_resolve as resolver
from server.knowledge.domain.docset import DocSetRow
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "insights.query runs as the analyst user, which chDB does not have"
)

SQL = "SELECT count(), uniqExact(source_uri), min(length(source_uri)) FROM docs_big"


@pytest_asyncio.fixture
async def analyst() -> AsyncIterator[None]:
    """The analyst user written to the test's ClickHouse, as `loom ch-setup` writes it."""
    async with _in_process.stores():
        await app.rewrite()
        yield


def _resolving(
    monkeypatch: pytest.MonkeyPatch, members: dict[str, list[DocSetRow]]
) -> dict[str, Any]:
    """Each set resolves to its `members`, each encoded as the call's form sends it;
    answers the caps the call resolved with and the most bytes a set took."""
    seen: dict[str, Any] = {}

    async def resolve(
        org: str, namespace: str, checked: Any, *, cap: int, byte_cap: int, encode: Any, **_: Any
    ) -> resolver.Resolved:
        sets = {}
        for name in checked:
            out = resolver.Collected()
            for row in members[name]:
                size, out.rows[row.source_uri] = encode(row)
                out.bytes += size
            sets[name] = out
        seen.update(cap=cap, byte_cap=byte_cap, bytes=max(s.bytes for s in sets.values()))
        return resolver.Resolved(sets, [], {}, mirror_unread=False)

    monkeypatch.setattr(resolver, "resolve", resolve)
    return seen


def _rows(*uris: str) -> list[DocSetRow]:
    return [
        DocSetRow(source_uri=uri, title="", tags=(), source_link="", dated_at=None, created_at=None)
        for uri in uris
    ]


async def _run(monkeypatch: pytest.MonkeyPatch, form: str, sql: str = SQL) -> Any:
    """`sql` in `form`, with an unfiltered set for each set it reads."""
    monkeypatch.setattr(app, "_doc_set_form", form)
    report = parse(sql)
    asked = InsightsQueryInput(
        org=unique_org("doc-sets-analyst"),
        namespace="docs",
        sql=sql,
        doc_sets={name: DocSetSpec() for name in report.sets},
    )
    return await app._run(asked, report)


async def test_ten_thousand_addresses_of_512_bytes_reach_the_statement_as_one_table(
    analyst: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a set of the default cap's size, each address 512 bytes, does not fit
    # one external table the analyst reads, or is cut on the way.
    members = [
        DocSetRow(
            source_uri=f"https://docs.example.com/{n:05d}/".ljust(512, "p"),
            title=f"Page {n}",
            tags=("incident",),
            source_link="https://docs.example.com/",
            dated_at=1_700_000_000 + n,
            created_at=None,
        )
        for n in range(10_000)
    ]
    seen = _resolving(monkeypatch, {"big": members})
    out = await _run(monkeypatch, "external")
    assert out.rows == [[10_000, 10_000, 512]]
    (report,) = out.doc_sets
    assert (report.documents, report.form, report.truncated) == (10_000, "external", False)
    assert seen["cap"] >= 10_000 and seen["bytes"] <= seen["byte_cap"]


async def test_the_parameter_form_carries_fifteen_hundred_members(
    analyst: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the parameter form's most members, within its byte bound, do not reach
    # the statement through the parameter the analyst's `WITH` unrolls.
    seen = _resolving(monkeypatch, {"big": _rows(*(f"{n:x}" for n in range(1_500)))})
    out = await _run(monkeypatch, "parameter")
    assert out.rows == [[1_500, 1_500, 1]]
    (report,) = out.doc_sets
    assert (report.documents, report.form) == (1_500, "parameter")
    assert seen["cap"] == 1_500 and seen["bytes"] <= seen["byte_cap"] == MAX_LIST_BYTES


@pytest.mark.parametrize("form", ["external", "parameter"])
async def test_a_categorisation_counts_each_member_under_the_first_set_that_holds_it(
    analyst: None, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    # Fails when a form counts a member under a later set than the first that holds it,
    # under two labels or none: `b` is in both tested sets, `d` in neither.
    _resolving(
        monkeypatch,
        {"all": _rows("a", "b", "c", "d"), "bug": _rows("a", "b"), "ops": _rows("b", "c")},
    )
    sql = (
        "SELECT multiIf(source_uri IN docs_bug, 'bug', source_uri IN docs_ops, 'ops', 'other')"
        " AS kind, count() AS n FROM docs_all GROUP BY kind ORDER BY kind"
    )
    out = await _run(monkeypatch, form, sql)
    assert out.rows == [["bug", 2], ["ops", 1], ["other", 1]]
    assert {report.form for report in out.doc_sets} == {form}


async def test_the_probe_reads_its_set_in_the_reserved_scope(
    analyst: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the probe of the forms reads as any org or namespace but the reserved
    # ones, or the analyst reads no external table on this ClickHouse.
    scopes: list[tuple[str, str]] = []
    run = store.run_statement

    async def recorded(sql: str, **kwargs: Any) -> Any:
        extra, names = kwargs["extra"], app._names()
        scopes.append((extra[names.org], extra[names.ns]))
        return await run(sql, **kwargs)

    monkeypatch.setattr(store, "run_statement", recorded)
    monkeypatch.setattr(app, "_doc_set_form", None)
    await app._probe_doc_set_form()
    assert app.doc_set_form() == "external"
    assert scopes == [(boundary.CANARY_ORG, boundary.CANARY_NAMESPACE)]
