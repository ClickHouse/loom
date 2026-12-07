"""knowledge.list's date range: the statement over `loom.documents`, run on
clickhouse-local against the real table, and the same rule over the copies a mirrored
source admits.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import source_listing
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import source_fields
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.serving import Serving
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_access, source_documents
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SINCE = datetime(2024, 3, 1, 12, 0, 0)
UNTIL = datetime(2024, 3, 31, 12, 0, 0)
WRITTEN = datetime(2025, 1, 1, tzinfo=UTC)  # when Loom wrote every copy below
MIRROR = "acl-" + "1" * 24
SID = "11111111-1111-4111-8111-111111111111"


def _doc(uri: str, *, source_date: str | None = None, written: str, version: int = 1) -> str:
    metadata = "{}" if source_date is None else f'{{"source_modified_at": "{source_date}"}}'
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, metadata, "
        f"version, ingested_at) VALUES ('o', 'ns', '{uri}', '{uri}', 'text', '{metadata}', "
        f"{version}, toDateTime('{written}', 'UTC'))"
    )


def _iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat()


@needs_clickhouse
def test_list_keeps_the_documents_dated_inside_the_range() -> None:
    """Both bounds are inclusive on the document's date, a document without a source
    date is judged by its write time, and a document written again is judged by its
    latest row: fails when a bound is exclusive, when the term reads `ingested_at`, or
    when it is applied before FINAL picks the row."""
    second = timedelta(seconds=1)
    old, inside = "2021-06-01 00:00:00", "2024-03-10 00:00:00"
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _doc("before", source_date=_iso(SINCE - second), written=inside),
        _doc("at-since", source_date=_iso(SINCE), written=old),
        _doc("at-until", source_date=_iso(UNTIL), written=old),
        _doc("after", source_date=_iso(UNTIL + second), written=inside),
        _doc("undated-written-inside", written=inside),
        _doc("undated-written-outside", written=old),
        # Dated inside the range by its first row, outside it by the row that replaced it.
        _doc("redated", source_date=_iso(SINCE), written=old),
        _doc("redated", source_date=_iso(UNTIL + second), written=old, version=2),
    ]
    rows = asyncio.run(
        documents_repo.list_with_chunk_counts(
            "o", ["ns"], dated=DateRange(SINCE, UNTIL), ch=LocalCH(*setup)
        )
    )
    assert {r["source_uri"] for r in rows} == {"at-since", "at-until", "undated-written-inside"}
    unbounded = asyncio.run(documents_repo.list_with_chunk_counts("o", ["ns"], ch=LocalCH(*setup)))
    assert len(unbounded) == 7


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """A plan over one mirrored source of `team`, and `add(uri, dated_at)` to put a copy
    in it; every copy is admitted and was written at `WRITTEN`."""
    docs: dict[tuple[str, str], dict[str, Any]] = {}
    sources = {(MIRROR, SID): "team"}
    plan = SimpleNamespace(
        org="acme",
        marked=True,
        failed=False,
        unread=False,
        discovery_sources=sources,
        discovery_reader=None,
        current=lambda _item: True,
    )

    def add(uri: str, dated_at: datetime) -> None:
        stored = f"{uri}#{SID}"
        docs[(MIRROR, stored)] = {
            "org": "acme",
            "namespace": MIRROR,
            "source_uri": stored,
            "version": 10,
            "revision": 0,
            "title": uri,
            "tags": ["source-id:" + SID],
            "ingested_at": WRITTEN,
            "dated_at": dated_at,
            "superseded_at": None,
        }

    async def check(candidates: list[dict[str, Any]], *, chunks: bool = False) -> list[Admitted]:
        return [
            Admitted(
                "team",
                c,
                dict(docs[(c["namespace"], c["source_uri"])]),
                serving=Serving(False, 0, 0, 9),
            )
            for c in candidates
        ]

    @asynccontextmanager
    async def discovery(org: str, selected: Any, coarse: Any) -> Any:
        async def rows() -> Any:
            for ns, stored in sorted(docs):
                yield {
                    "namespace": ns,
                    "source_uri": stored,
                    "public_namespace": "team",
                    "public_uri": stored.rsplit("#", 1)[0],
                }

        yield rows()

    plan.check = AsyncMock(side_effect=check)
    monkeypatch.setattr(source_documents.pg, "enabled", lambda: False)
    monkeypatch.setattr(source_documents, "list_candidates", discovery)
    monkeypatch.setattr(source_documents, "ordinary_families", AsyncMock(return_value=set()))
    return plan, add


async def _selected(plan: Any, **fields: Any) -> list[str]:
    input = KnowledgeListInput(org="acme", namespace="team", **fields)
    items = await source_listing.select(plan, input, None, namespaces=["team"])
    return sorted(source_listing._family(item)[1] for item in items)


async def test_list_filters_by_date_under_a_mirror(mirror: tuple[Any, Any]) -> None:
    """A mirrored copy is listed by the same rule as an ordinary document: its date
    inside the range, both bounds inclusive, and the write time for a copy without a
    source date. The range is applied before the page is cut, so a page of one still
    finds the one copy inside it: fails when the mirrored list ignores the range, reads
    the write time of a dated copy, or filters after the cut."""
    plan, add = mirror
    second = timedelta(seconds=1)
    add("gdrive:before", SINCE - second)
    add("gdrive:at-since", SINCE)
    add("gdrive:at-until", UNTIL)
    add("gdrive:after", UNTIL + second)
    add("gdrive:undated", source_fields.dated_at(None, WRITTEN))
    since, until = SINCE.replace(tzinfo=UTC), UNTIL.replace(tzinfo=UTC)
    assert await _selected(plan, since=since, until=until) == ["gdrive:at-since", "gdrive:at-until"]
    assert await _selected(plan, since=until + second) == ["gdrive:after", "gdrive:undated"]
    assert await _selected(plan, until=since - second) == ["gdrive:before"]
    assert await _selected(plan, since=WRITTEN, until=WRITTEN, limit=1) == ["gdrive:undated"]
    assert len(await _selected(plan)) == 5


def test_a_head_row_is_dated_as_the_column_dates_a_document() -> None:
    """Under the Postgres authority a mirrored copy's date comes from its head: the
    stored source date, or the write time when the head holds none or a text that is no
    such time. Fails when a head without a source date gets no date, which would drop
    every such copy from a dated list."""
    written = datetime(2025, 1, 1, 8, 0, tzinfo=UTC)
    dated = source_access._dated({"ingested_at": written}, "2024-03-01T12:00:00+00:00")
    assert dated["dated_at"] == SINCE.replace(tzinfo=UTC)
    for absent in (None, "", "yesterday", "2024-03-01T12:00:00", "2150-01-01T00:00:00+00:00"):
        assert source_access._dated({"ingested_at": written}, absent)["dated_at"] == written
    assert "dated_at" not in source_access._dated({}, "2024-03-01T12:00:00+00:00")
