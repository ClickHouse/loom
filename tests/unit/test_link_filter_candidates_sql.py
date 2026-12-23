"""The candidate read of a `not_linked` filter, run on clickhouse-local against the real
documents table: the live documents of its namespaces in key order past a position, under
each filter a document row answers, a document whose source records no date passing a
date filter, and none of the copies the request withholds."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.tag_sql import TagFilter
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.source_fields import CREATED_KEY, DATE_KEY
from server.knowledge.store.item_links import CandidateFilter, witness_candidates
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
SOURCE = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
COPY = assigned_uri(SOURCE, "doc-1")


def _doc(
    uri: str,
    *,
    ns: str = "pub",
    org: str = ORG,
    tags: Iterable[str] = (),
    version: int = 1,
    deleted: bool = False,
    **metadata: str,
) -> str:
    gone = "toDateTime('2026-05-02 00:00:00')" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata, "
        f"version, superseded_at, ingested_at) VALUES ('{org}', '{ns}', '{uri}', 'text', "
        f"{list(tags)!r}, '{json.dumps(metadata)}', {version}, {gone}, "
        "toDateTime('2026-05-01 00:00:00'))"
    )


SETUP = [
    ddl("documents"),
    _doc("docs/a.md", tags=("source:tracker", "state:closed")),
    _doc("docs/b.md", tags=("state:closed",)),
    _doc("docs/c.md"),
    _doc("docs/c.md", version=2, deleted=True),
    _doc("notes/d.md", **{DATE_KEY: "2026-01-01T00:00:00Z"}),
    _doc("notes/e.md", **{CREATED_KEY: "2026-06-01T00:00:00Z"}),
    _doc("notes/f.md", **{CREATED_KEY: "2026-01-01T00:00:00Z"}),
    # a meeting's copy: finished in June, of a meeting held in January
    _doc(
        "meetings/m.md",
        ns="rec",
        source_kind="recording",
        **{DATE_KEY: "2026-06-01T00:00:00Z", CREATED_KEY: "2026-01-01T00:00:00Z"},
    ),
    _doc("docs/g.md", ns="team"),
    _doc(COPY, ns="team"),
    _doc("docs/h.md", org="other"),
]


@pytest.fixture(autouse=True)
def _scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets or ())))

    monkeypatch.setattr(label_scope, "scope", scope)


async def read(
    f: CandidateFilter | None = None,
    *,
    after: tuple[str, str] = ("", ""),
    n: int = 100,
    exclude: Any = None,
) -> list[tuple[str, str]]:
    rows: list[dict[str, Any]] = await witness_candidates(
        ORG, f or CandidateFilter(("pub",)), after=after, n=n, exclude=exclude, ch=LocalCH(*SETUP)
    )
    return [(r["namespace"], r["source_uri"]) for r in rows]


def pub(*uris: str) -> list[tuple[str, str]]:
    return [("pub", u) for u in uris]


async def test_live_documents_of_the_namespaces_in_key_order_past_a_position() -> None:
    assert await read() == pub("docs/a.md", "docs/b.md", "notes/d.md", "notes/e.md", "notes/f.md")
    assert await read(n=2) == pub("docs/a.md", "docs/b.md")
    assert await read(after=("pub", "docs/b.md"), n=2) == pub("notes/d.md", "notes/e.md")
    assert await read(CandidateFilter(("pub", "team")), n=1, after=("pub", "notes/f.md")) == [
        ("team", "docs/g.md")
    ]
    assert await read(CandidateFilter(())) == []


async def test_the_filters_a_document_row_answers() -> None:
    tracker = ("pub", "source:tracker")
    assert await read(CandidateFilter(("pub",), source_homes=(tracker,))) == pub("docs/a.md")
    # a source's tag counts only in the namespace that holds its documents
    elsewhere = CandidateFilter(("pub",), source_homes=(("team", "source:tracker"),))
    assert await read(elsewhere) == []
    closed = TagFilter(("state:closed",), "exact_any")
    assert await read(CandidateFilter(("pub",), tags=closed)) == pub("docs/a.md", "docs/b.md")
    not_closed = TagFilter((), "exact_any", ("state:closed",))
    assert await read(CandidateFilter(("pub",), tags=not_closed, uri_prefixes=("docs/",))) == []
    assert await read(CandidateFilter(("pub",), uri_prefixes=("notes/", "docs/b"))) == pub(
        "docs/b.md", "notes/d.md", "notes/e.md", "notes/f.md"
    )


async def test_a_date_filter_keeps_a_document_its_source_dates_not() -> None:
    march = datetime(2026, 3, 1)
    dated = CandidateFilter(("pub",), dated=DateRange(since=march))
    assert await read(dated) == pub("docs/a.md", "docs/b.md", "notes/e.md", "notes/f.md")
    assert await read(CandidateFilter(("pub",), dated=DateRange(until=march))) == pub(
        "docs/a.md", "docs/b.md", "notes/d.md", "notes/e.md", "notes/f.md"
    )
    created = CandidateFilter(("pub",), created=DateRange(since=march))
    assert await read(created) == pub("docs/a.md", "docs/b.md", "notes/d.md", "notes/e.md")
    # an unset date compares a meeting's copy by when the meeting was held
    before = DateRange(until=march)
    assert await read(CandidateFilter(("rec",), dated=before)) == []
    kinds = CandidateFilter(("rec",), dated=before, created_kinds=("recording",))
    assert await read(kinds) == [("rec", "meetings/m.md")]


async def test_the_copies_the_request_withholds_are_no_candidates() -> None:
    team = CandidateFilter(("team",))
    assert await read(team) == [("team", "docs/g.md"), ("team", COPY)]
    held = Withheld(pairs=frozenset({("team", SOURCE)}))
    assert await read(team, exclude=held.sql) == [("team", "docs/g.md")]
    assert await read(team, exclude=Withheld().sql) == [("team", "docs/g.md"), ("team", COPY)]
