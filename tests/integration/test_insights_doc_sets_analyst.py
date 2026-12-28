"""Document sets of `insights.query` as the analyst user reads them, on the test's own
ClickHouse: a set at its full size reaches the statement in each form, and the probe of
the forms reads its one-row set in the reserved scope.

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


def _resolving(monkeypatch: pytest.MonkeyPatch, members: list[DocSetRow]) -> dict[str, Any]:
    """Every set resolves to `members`, each encoded as the call's form sends it; answers
    the caps the call resolved with and the bytes the members took."""
    seen: dict[str, Any] = {}

    async def resolve(
        org: str, namespace: str, checked: Any, *, cap: int, byte_cap: int, encode: Any, **_: Any
    ) -> resolver.Resolved:
        sets = {}
        for name in checked:
            out = resolver.Collected()
            for row in members:
                size, out.rows[row.source_uri] = encode(row)
                out.bytes += size
            sets[name] = out
        seen.update(cap=cap, byte_cap=byte_cap, bytes=max(s.bytes for s in sets.values()))
        return resolver.Resolved(sets, [], {}, mirror_unread=False)

    monkeypatch.setattr(resolver, "resolve", resolve)
    return seen


async def _run(monkeypatch: pytest.MonkeyPatch, form: str) -> Any:
    monkeypatch.setattr(app, "_doc_set_form", form)
    asked = InsightsQueryInput(
        org=unique_org("doc-sets-analyst"), namespace="docs", sql=SQL, doc_sets={"big": {}}
    )
    return await app._run(asked, parse(asked.sql))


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
    seen = _resolving(monkeypatch, members)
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
    members = [
        DocSetRow(
            source_uri=f"{n:x}", title="", tags=(), source_link="", dated_at=None, created_at=None
        )
        for n in range(1_500)
    ]
    seen = _resolving(monkeypatch, members)
    out = await _run(monkeypatch, "parameter")
    assert out.rows == [[1_500, 1_500, 1]]
    (report,) = out.doc_sets
    assert (report.documents, report.form) == (1_500, "parameter")
    assert seen["cap"] == 1_500 and seen["bytes"] <= seen["byte_cap"] == MAX_LIST_BYTES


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
