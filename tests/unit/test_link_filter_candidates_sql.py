"""The candidate read of a `not_linked` filter, run on clickhouse-local against the real
documents table: the live documents of its namespaces in key order past a position, under
each filter a document row answers, a document whose source records no date passing a
date filter, none of the copies the request withholds, and, over a mirror, the copies of
the sources it names whose stored keys may admit the reader or whose observed source the
reader presents to."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.core.tag_sql import TagFilter
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.observed import presenter_set_id
from server.knowledge.domain.source_fields import CREATED_KEY, DATE_KEY
from server.knowledge.domain.sources import mirror_uri, source_id_tag
from server.knowledge.store.item_links import CandidateFilter, witness_candidates
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
SOURCE = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
COPY = assigned_uri(SOURCE, "doc-1")
# A mirror, under a name the table's constraint stores an access list in, and the two
# mirrored sources whose copies it holds.
MIRROR = "acl-" + "1" * 24
PLANS = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ONE, TWO, THREE = (f"doc://made-up/{name}" for name in ("one", "two", "three"))
# The mirror of an observed source, whose copy's list names a presenter set and stores no
# key.
SEEN_MIRROR = "acl-" + "2" * 24
OBSERVED = "33333333-3333-4333-8333-333333333333"


def _doc(
    uri: str,
    *,
    ns: str = "pub",
    org: str = ORG,
    tags: Iterable[str] = (),
    version: int = 1,
    deleted: bool = False,
    access: AccessList | None = None,
    **metadata: str,
) -> str:
    gone = "toDateTime('2026-05-02 00:00:00')" if deleted else "NULL"
    access_json = to_json(access) if access is not None else ""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata, "
        f"access_json, version, superseded_at, ingested_at) VALUES ('{org}', '{ns}', '{uri}', "
        f"'text', {list(tags)!r}, '{json.dumps(metadata)}', '{access_json}', {version}, {gone}, "
        "toDateTime('2026-05-01 00:00:00'))"
    )


def _copy(address: str, source: str, access: AccessList) -> str:
    """The copy of `source`'s document at `address` in the mirror, under `access`."""
    return _doc(
        mirror_uri(address, source), ns=MIRROR, tags=(source_id_tag(source),), access=access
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
    _copy(ONE, PLANS, AccessList(emails=("u1@org-a.example",))),
    _copy(TWO, PLANS, AccessList(anyone=True)),
    _copy(THREE, PLANS, AccessList(emails=("u2@org-a.example",))),
    _copy(ONE, OTHER, AccessList(emails=("u1@org-a.example",))),
    _doc(
        mirror_uri(ONE, OBSERVED),
        ns=SEEN_MIRROR,
        tags=(source_id_tag(OBSERVED),),
        access=AccessList(presenters=presenter_set_id(["u1@org-a.example"])),
    ),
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


async def test_the_documents_a_native_withhold_leaves_out_are_no_candidates() -> None:
    """The candidate read leaves out what a native withhold leaves out: the documents of a
    withheld source, and every one with a `source:` tag where the withhold cards could not
    be read; the copies of an unread namespace stay in."""
    kept = pub("docs/b.md", "notes/d.md", "notes/e.md", "notes/f.md")
    tagged = Withheld(
        org=ORG, tagged=frozenset({("pub", "source:tracker")}), unread=frozenset({"team"})
    )
    assert await read(exclude=tagged.past_bound_only().sql) == kept
    unread = Withheld(org=ORG, unread_native=frozenset({"pub"}))
    assert await read(exclude=unread.past_bound_only().sql) == kept
    team = CandidateFilter(("team",))
    assert await read(team, exclude=tagged.past_bound_only().sql) == [
        ("team", "docs/g.md"),
        ("team", COPY),
    ]


async def test_a_mirror_read_keeps_the_copies_of_its_sources_whose_keys_may_admit_the_reader() -> (
    None
):
    """Fails when a read of a mirror keeps a copy of a source it does not name, or one
    whose stored keys hold none of the reader's, or when a filter with neither term adds
    one to the statement."""
    plans, other = source_id_tag(PLANS), source_id_tag(OTHER)

    def copies(*kept: tuple[str, str]) -> list[tuple[str, str]]:
        return sorted((MIRROR, mirror_uri(address, source)) for address, source in kept)

    every = copies((ONE, PLANS), (TWO, PLANS), (THREE, PLANS), (ONE, OTHER))
    assert await read(CandidateFilter((MIRROR,))) == every
    assert await read(CandidateFilter((MIRROR,), source_tags=(plans,))) == copies(
        (ONE, PLANS), (TWO, PLANS), (THREE, PLANS)
    )
    keys = ("anyone", "e:u1@org-a.example")
    assert await read(CandidateFilter((MIRROR,), source_tags=(plans,), access_keys=keys)) == (
        copies((ONE, PLANS), (TWO, PLANS))
    )
    assert await read(CandidateFilter((MIRROR,), source_tags=(plans, other), access_keys=keys)) == (
        copies((ONE, PLANS), (TWO, PLANS), (ONE, OTHER))
    )
    # no stored key of the reader: no copy, where no key term keeps every copy
    assert await read(CandidateFilter((MIRROR,), source_tags=(plans,), access_keys=())) == []
    # the other filters hold over a mirror as they do over a namespace searched
    assert await read(
        CandidateFilter((MIRROR,), source_tags=(plans,), access_keys=keys, uri_prefixes=(TWO,))
    ) == copies((TWO, PLANS))


async def test_a_mirror_read_by_keys_keeps_the_copies_of_the_observed_sources_it_names() -> None:
    """Fails when a mirror read by the reader's keys leaves out the copy of an observed
    source it names, whose list stores no key, or keeps such a copy by no tag."""
    plans, seen = source_id_tag(PLANS), source_id_tag(OBSERVED)
    both = CandidateFilter(
        (MIRROR, SEEN_MIRROR), source_tags=(plans, seen), access_keys=("anyone",)
    )
    two = (MIRROR, mirror_uri(TWO, PLANS))
    observed = (SEEN_MIRROR, mirror_uri(ONE, OBSERVED))
    assert await read(both) == [two]
    assert await read(replace(both, observed_tags=(seen,))) == [two, observed]
    # the tag keeps the copy where no stored key admits the reader
    assert await read(replace(both, access_keys=(), observed_tags=(seen,))) == [observed]


async def test_a_capped_shadow_s_candidate_carries_the_entries_its_check_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capped shadow's statement judges a row by the entries of its `input_namespaces`,
    and so does the reader's check of each candidate (`label_scope.admits`). Fails when
    the read does not select them: the check leaves out a candidate the statement
    admitted, and `not_linked` keeps a document whose links it never judged."""
    shadow = naming.shadow_of("pub")
    entries = ["r1#0"]
    label = label_scope.label_identity(entries, 0)
    scope = LabelScope(
        targets=("pub",),
        capped=frozenset({shadow}),
        org=ORG,
        admit=label_scope.AdmitContext(frozenset(entries)),
    )

    async def capped(org: str, targets: Iterable[str] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", capped)
    labelled = [
        ddl("label_sets"),
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces) "
        f"VALUES ('{ORG}', '{shadow}', {label}, {entries!r})",
        "INSERT INTO loom.documents (org, namespace, source_uri, content, label_set_id, "
        f"input_namespaces, version, ingested_at) VALUES ('{ORG}', '{shadow}', 'docs/l.md', "
        f"'text', {label}, {entries!r}, 1, toDateTime('2026-05-01 00:00:00'))",
    ]

    rows: list[dict[str, Any]] = await witness_candidates(
        ORG, CandidateFilter(("pub",)), after=("", ""), n=100, ch=LocalCH(*SETUP, *labelled)
    )

    assert (shadow, "docs/l.md") in [(r["namespace"], r["source_uri"]) for r in rows]
    assert all(label_scope.admits(r, scope) for r in rows)
