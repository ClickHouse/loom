"""A search's facet filters and counts against a ClickHouse server, through the profile,
sync write and search calls in this process: a value, set or range condition keeps
exactly the items whose live facet matches, an enum value in any case; `facet_counts`
counts each field's values over every readable item that passes the filters, whatever
the query's words, the reranker or the page, with the values past `facet_values` in
`other_count` and the items without a value in `missing`, from one statement over the
facet table whose shape the words do not change; an item written twice counts once; a
field no source declares refuses before any search read; `search.query` answers the
same counts at its top level and the same refusals as its own; a reader's counts and
refusals hold nothing of a namespace or an org it cannot read; an `insights.query`
document set with facets holds exactly the items a search with the same filters lists
and counts; a hit carries its live facet values when `fields` names `facets`, a mirrored
copy's read where the copy is stored; an observed copy counts only for a presenter its
set names whose listing is fresh; and an empty query lists every item a facet filter
keeps, with the counts of that filter set.

A defect these fail on: a facet term ClickHouse refuses, a range compared on the wrong
column or type, an enum value matched in a spelling no item stores, counts read from the
ranked page instead of the count set, a count or a counts statement that moves with the
query's words, a stored revision counted twice, a window function that counts the
listed values only, a `search.query` that leaves the counts inside its knowledge
section or serves a refused facet as an unavailable section, and a count or a declared
field read from a namespace or org the reader cannot read, a document set that drops its
facets, and a hit's facets read at its served address rather than where it is stored.
The statement shapes and the
folding are the unit tests' (`test_facet_filters.py`, `test_facet_counts_sql.py`), and
the ledger's projection of the counted fields `test_event_args.py`'s.
Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.ch import quota_key_var
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    coverage_sources,
    item_links_read,
    item_links_write,
    knowledge_search,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from server.settings import settings
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
PROFILE = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": "component",
                "field": "component",
                "type": "keyword",
                "rule": {"kind": "field", "path": "component"},
            },
            {
                "id": "points",
                "field": "points",
                "type": "number",
                "rule": {"kind": "field", "path": "points"},
            },
            {
                "id": "opened",
                "field": "opened",
                "type": "datetime",
                "rule": {"kind": "field", "path": "opened"},
            },
            {
                "id": "release",
                "field": "release",
                "type": "version",
                "rule": {"kind": "field", "path": "release"},
            },
            {
                "id": "severity",
                "field": "severity",
                "type": "enum",
                "values": ["High", "Low"],
                "rule": {"kind": "field", "path": "severity"},
            },
        ]
    }
)
BASE = "https://tracker.example.com/acme/"
# (item, its metadata: component values, points, when it was opened, its release and its
# severity as its source wrote it, which the write stores in the declared spelling)
ITEMS: list[tuple[str, dict[str, Any]]] = [
    (
        "1",
        {
            "component": ["A"],
            "points": 3,
            "opened": "2026-01-05T10:00:00.250Z",
            "release": "26.9",
            "severity": "high",
        },
    ),
    (
        "2",
        {
            "component": ["A", "B"],
            "points": 8,
            "opened": "2026-01-20T10:00:00Z",
            "release": "26.10",
            "severity": "HIGH",
        },
    ),
    (
        "3",
        {
            "component": ["B"],
            "points": 5,
            "opened": "2026-02-01T00:00:00Z",
            "release": "26.10.2",
            "severity": "low",
        },
    ),
    ("4", {"points": 1, "opened": "2026-03-01T00:00:00Z", "release": "27.1"}),
]
# A second namespace, whose source declares one field more.
OPS = "ops"
OPS_BASE = "https://tracker.example.com/acme-ops/"
OPS_PROFILE = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": "component",
                "field": "component",
                "type": "keyword",
                "rule": {"kind": "field", "path": "component"},
            },
            {
                "id": "escalation",
                "field": "escalation",
                "type": "keyword",
                "rule": {"kind": "field", "path": "escalation"},
            },
        ]
    }
)
OPS_ITEMS: list[tuple[str, dict[str, Any]]] = [
    ("o1", {"component": ["A"], "escalation": "pager"}),
    ("o2", {"component": ["C"], "escalation": "email"}),
]


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    coverage_sources.reset()
    yield
    coverage_sources.reset()


async def _as[T](
    org: str, call: Callable[[], Awaitable[T]], role: Role = Role.VIEWER, ns: str = NS
) -> T:
    """`call()` awaited as a person of `org` with `role` in `ns`."""
    caller = AuthInfo(
        subject="ops@example.com", org=org, namespaces=(ns,), roles=(role,), is_service_account=True
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _world(
    ch_client: Any,
    org: str,
    *,
    ns: str = NS,
    profile: SourceProfile = PROFILE,
    items: list[tuple[str, dict[str, Any]]] = ITEMS,
    base: str = BASE,
) -> KnowledgeSource:
    """The source of `ns` with its profile applied and every item of `items` synced, the
    first twice, so one item holds two stored revisions."""
    seed_source(ch_client, org, ns, NAME)
    src = await sources_store.get_source(org, ns, NAME)
    assert src is not None
    await _as(org, lambda: source_profile.apply(src, profile), Role.ADMIN, ns)
    for i, (item, meta) in enumerate([items[0], *items]):
        await _write(src, base, item, meta, i)
    await drain()
    return src


async def _write(src: KnowledgeSource, base: str, item: str, meta: dict[str, Any], i: int) -> None:
    """Item `item` of `src` synced at revision `i` with `meta`."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            {"id": item, "name": f"Ticket {item}", "modifiedTime": _now(i)},
            base + item,
            f"Checkout ticket TK-{item}, revision {i}.",
            ingested_format="",
            extra_metadata=meta,
        )


def _now(i: int) -> str:
    return datetime.now(UTC).replace(microsecond=0, second=i % 60).isoformat()


async def _search(org: str, query: str = "checkout", **kw: Any) -> dict[str, Any]:
    out = await _as(
        org,
        lambda: knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(org=org, namespace=NS, namespace_scope="this", query=query, **kw)
        ),
    )
    return out.model_dump()


def _uris(found: dict[str, Any]) -> list[str]:
    return sorted({h["source_uri"].removeprefix(BASE) for h in found["results"]})


def _counted(found: dict[str, Any], field: str = "component") -> dict[str, int]:
    return {v["value"]: v["count"] for v in found["facet_counts"][field]["values"]}


async def test_filters_keep_the_matching_items(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facet-filters")
    async with stores():
        await _world(ch_client, org)
        component = await _search(org, facets={"component": "A"}, top_k=10)
        either = await _search(org, facets={"component": ["A", "B"]}, top_k=10)
        ranged = await _search(org, facets={"points": {"gte": 4, "lte": 8}}, top_k=10)
        both = await _search(org, facets={"component": "B", "points": {"lte": 5}}, top_k=10)
        january = await _search(
            org, facets={"opened": {"gte": "2026-01-05T10:00:00.250Z", "lte": "2026-01-31"}}
        )
        later = await _search(org, facets={"opened": {"gte": "2026-01-05T10:00:00.300Z"}})
        releases = await _search(org, facets={"release": {"gte": "26.10", "lte": "26.10.2"}})
        severe = await _search(org, facets={"severity": "HIGH"}, top_k=10)
        with pytest.raises(ValidationError) as misspelt:
            await _search(org, facets={"severity": "hgih"})
        with pytest.raises(ValidationError) as unknown:
            await _search(org, facets={"nope": "x"})
    assert _uris(component) == ["1", "2"]
    assert _uris(either) == ["1", "2", "3"]
    assert _uris(ranged) == ["2", "3"]
    assert _uris(both) == ["3"]
    # A bound keeps its milliseconds; a version compares by its parts.
    assert _uris(january) == ["1", "2"]
    assert _uris(later) == ["2", "3", "4"]
    assert _uris(releases) == ["2", "3"]
    # An enum value in any case matches the declared spelling each write stored; one no
    # source declares refuses rather than matching nothing.
    assert _uris(severe) == ["1", "2"]
    assert misspelt.value.extra["reason"] == "facet_value_invalid"
    assert unknown.value.extra["reason"] == "unknown_facet"
    assert unknown.value.extra["declared"] == [
        "component",
        "opened",
        "points",
        "release",
        "severity",
    ]


async def test_counts_cover_every_item_the_filters_keep(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facet-counts")
    async with stores():
        await _world(ch_client, org)
        whole = await _search(org, facet_counts=["component", "points"], top_k=1)
        with pytest.raises(ValidationError) as range_type:
            await _search(org, facets={"component": {"gte": "A"}})
        cut = await _search(org, facet_counts=["component"], facet_values=1, top_k=1)
        filtered = await _search(org, facets={"points": {"gte": 4}}, facet_counts=["component"])
    # Every item counts, not the one hit the page holds; the item written twice once.
    assert len(whole["results"]) == 1
    assert whole["facet_counts"]["component"] == {
        "values": [{"value": "A", "count": 2}, {"value": "B", "count": 2}],
        "other_count": 0,
        "distinct_values": 2,
        "missing": 1,
    }
    assert whole["facet_counts"]["points"]["distinct_values"] == 4
    assert whole["facet_counts"]["points"]["missing"] == 0
    assert whole["coverage"]["facet_counts_scope"] == "filters"
    assert range_type.value.extra["reason"] == "facet_range_type"
    assert not [leg for leg in whole["coverage"]["legs"] if leg["leg"] == "facet_counts"]
    assert cut["facet_counts"]["component"] == {
        "values": [{"value": "A", "count": 2}],
        "other_count": 2,
        "distinct_values": 2,
        "missing": 1,
    }
    assert filtered["facet_counts"]["component"] == {
        "values": [{"value": "B", "count": 2}, {"value": "A", "count": 1}],
        "other_count": 0,
        "distinct_values": 2,
        "missing": 0,
    }


async def test_search_query_answers_the_counts(ch_client: Any, gate_open: None) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import handle_search

    org = unique_org("facet-query")
    async with stores():
        await _world(ch_client, org)
        out = await _as(
            org,
            lambda: handle_search(
                SearchInput(
                    org=org,
                    namespace=NS,
                    namespace_scope="this",
                    query="checkout",
                    facets={"component": "B"},
                    facet_counts=["component"],
                    min_similarity=0,
                )
            ),
        )
    dumped = out.model_dump()
    assert dumped["facet_counts"]["component"]["values"] == [
        {"value": "B", "count": 2},
        {"value": "A", "count": 1},
    ]
    assert "facet_counts" not in dumped["knowledge"]
    assert dumped["coverage"]["facet_counts_scope"] == "filters"
    legs = {leg["leg"]: leg for leg in dumped["coverage"]["legs"]}
    assert legs["memory"]["state"] == "skipped" and legs["memory"]["reason"] == "filtered_out"


async def test_search_query_refuses_a_facet_as_knowledge_search_does(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import handle_search

    org = unique_org("facet-query-refused")

    async def query(**kw: Any) -> Any:
        return await _as(
            org,
            lambda: handle_search(
                SearchInput(org=org, namespace=NS, namespace_scope="this", query="checkout", **kw)
            ),
        )

    monkeypatch.setattr(settings, "knowledge_facet_count_max_fields", 1)
    async with stores():
        await _world(ch_client, org)
        with pytest.raises(ValidationError) as unknown:
            await query(facets={"nope": "x"})
        with pytest.raises(ValidationError) as over:
            await query(facet_counts=["component", "points"])
    # A 422 with the refusal's reason and extras, not a knowledge leg left unavailable.
    assert (unknown.value.status_code, unknown.value.extra["reason"]) == (422, "unknown_facet")
    assert unknown.value.extra["declared"] == [
        "component",
        "opened",
        "points",
        "release",
        "severity",
    ]
    assert (over.value.status_code, over.value.extra["reason"]) == (422, "limit_exceeded")
    assert (over.value.extra["setting"], over.value.extra["limit"], over.value.extra["count"]) == (
        "knowledge_facet_count_max_fields",
        1,
        2,
    )


async def test_a_doc_set_holds_the_items_the_same_filters_list_and_count(
    ch_client: Any, gate_open: None
) -> None:
    from server.knowledge.api.models_docset import DocSetSpec
    from server.knowledge.app import doc_set_resolve

    org = unique_org("facet-doc-set")
    facets: dict[str, Any] = {"component": ["A", "B"], "points": {"lte": 5}}

    async def sets(**spec: Any) -> doc_set_resolve.Resolved:
        checked = await doc_set_resolve.check(org, NS, {"picked": DocSetSpec.model_validate(spec)})
        return await doc_set_resolve.resolve(
            org,
            NS,
            checked,
            cap=100,
            byte_cap=1 << 20,
            encode=lambda row: (1, row.source_uri),
            timeout_s=30,
        )

    async with stores():
        await _world(ch_client, org)
        resolved = await _as(org, lambda: sets(facets=facets))
        listed: list[str] = []
        cursor = None
        while True:
            page = await _search(
                org,
                query="",
                search_mode="lexical",
                order="recent",
                top_k=1,
                facets=facets,
                **({"cursor": cursor} if cursor else {}),
            )
            listed += _uris(page)
            if not (cursor := page.get("next_cursor")):
                break
        counted = await _search(org, facets=facets, facet_counts=["points"])
        with pytest.raises(ValidationError) as unknown:
            await _as(org, lambda: sets(facets={"nope": "x"}))
    members = sorted(uri.removeprefix(BASE) for uri in resolved.sets["picked"].rows)
    assert members == ["1", "3"]
    assert sorted(set(listed)) == members
    # `points` holds one value an item: its counts and `missing` sum to the count set.
    points = counted["facet_counts"]["points"]
    assert sum(v["count"] for v in points["values"]) + points["missing"] == len(members)
    assert (unknown.value.extra["reason"], unknown.value.extra["name"]) == (
        "unknown_facet",
        "picked",
    )


async def test_a_hit_carries_its_facet_values_when_fields_names_them(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("facet-hits")
    async with stores():
        await _world(ch_client, org)
        asked = await _search(org, fields=["title", "facets"], top_k=10)
        plain = await _search(org, top_k=10)
    held = {h["source_uri"].removeprefix(BASE): h["facets"] for h in asked["results"]}
    assert sorted(held) == ["1", "2", "3", "4"]
    assert {item: values.get("component") for item, values in held.items()} == {
        "1": ["A"],
        "2": ["A", "B"],
        "3": ["B"],
        "4": None,
    }
    # The declared spelling each write stored, not the one its source sent.
    assert held["2"]["severity"] == ["High"]
    assert set(held["4"]) == {"opened", "points", "release"}
    assert all("facets" not in h for h in plain["results"])


async def test_an_empty_query_lists_the_facet_set_and_counts_it_whole(
    ch_client: Any, gate_open: None
) -> None:
    """`search.query` with an empty query and a facet filter lists every item the filter
    keeps, one hit per document, matched by the filters alone, with the order named in
    `applied`; its counts are the filter set's whatever `top_k`, and the answer says
    they cover the filters."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import handle_search

    org = unique_org("facet-listing")

    async def listing(top_k: int) -> dict[str, Any]:
        out = await _as(
            org,
            lambda: handle_search(
                SearchInput(
                    org=org,
                    namespace=NS,
                    namespace_scope="this",
                    query="",
                    facets={"component": ["A", "B"]},
                    facet_counts=["component"],
                    top_k=top_k,
                )
            ),
        )
        return out.model_dump()

    async with stores():
        await _world(ch_client, org)
        one = await listing(1)
        every = await listing(50)
    hits = every["knowledge"]["results"]
    assert sorted(h["source_uri"].removeprefix(BASE) for h in hits) == ["1", "2", "3"]
    assert {tuple(h["matched_by"]) for h in hits} == {("filter",)}
    assert len(one["knowledge"]["results"]) == 1
    order = [a for a in every["applied"] if a["field"] == "order"]
    assert [(a["served"], a["reason"]) for a in order] == [("recent", "no_query")]
    assert one["facet_counts"] == every["facet_counts"]
    assert every["facet_counts"]["component"] == {
        "values": [{"value": "A", "count": 2}, {"value": "B", "count": 2}],
        "other_count": 0,
        "distinct_values": 2,
        "missing": 0,
    }
    assert every["coverage"]["facet_counts_scope"] == "filters"


async def _reader_search(
    org: str, subject: str, claim: tuple[str, ...] = (NS,), **kw: Any
) -> dict[str, Any]:
    """A search as `subject`, a person whose token names the namespaces of `claim`, in a
    task of its own with its own request bag, as the transport runs one, so its fan-out
    and its read of a mirror are this request's alone."""
    import asyncio
    import uuid

    from server.auth.context import set_current_auth
    from server.core import request_work

    async def call() -> dict[str, Any]:
        set_current_auth(
            AuthInfo(
                subject=subject,
                org=org,
                namespaces=claim,
                roles=(Role.VIEWER,),
                is_service_account=False,
                session_id=str(uuid.uuid4()),
            )
        )
        with request_work.bind(request_work.RequestWork()):
            out = await knowledge_search.handle_knowledge_search(
                KnowledgeSearchInput(
                    **{"org": org, "namespace": NS, "namespace_scope": "this", "query": "checkout"}
                    | kw
                )
            )
        return out.model_dump()

    return await asyncio.create_task(call())


async def _keyed(org: str, key: str, **kw: Any) -> dict[str, Any]:
    """`_search` with its statements sent under the ClickHouse quota key `<org>:<key>`,
    which names them in system.query_log."""
    token = quota_key_var.set(f"{org}:{key}")
    try:
        return await _search(org, **kw)
    finally:
        quota_key_var.reset(token)


def _facet_statements(ch_client: Any, org: str, key: str) -> list[int]:
    """The normalized hash of each finished statement sent under `<org>:<key>` that read
    loom.document_facets."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT normalized_query_hash FROM system.query_log WHERE type = 'QueryFinish' "
        "AND event_date >= yesterday() AND quota_key = {key:String} "
        "AND has(tables, 'loom.document_facets')",
        parameters={"key": f"{org}:{key}"},
    ).result_rows
    return [int(h) for (h,) in rows]


async def test_counts_do_not_move_with_the_ranking(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facet-ranking")
    ask: dict[str, Any] = {"facet_counts": ["component"]}
    async with stores():
        await _world(ch_client, org)
        base = await _keyed(org, "base", **ask)
        other_words = await _keyed(org, "words", query="harbour pilot", **ask)
        unranked = await _keyed(org, "unranked", rerank="none", top_k=1, **ask)
        any_words = [
            await _keyed(org, f"any-{n}", query=q, match="any", **ask)
            for n, q in enumerate(("checkout ticket", "ticket revision"))
        ]
        literal = await _search(org, contains="tk-2", **ask)
        whole = await _search(org, contains="tk-2", contains_whole=True, **ask)
        every = await _search(org, query="checkout harbour", match="all", **ask)
        past = await _search(org, facet_values=2000, **ask)
    counts = base["facet_counts"]
    assert _counted(base) == {"A": 2, "B": 2}
    # Words, the reranker and the page move the hits, never the counts.
    assert other_words["facet_counts"] == counts
    assert unranked["facet_counts"] == counts
    assert [a["facet_counts"] for a in any_words] == [counts, counts]
    # Each of those searches read the facet table in one statement, the same one.
    keys = ("base", "words", "unranked", "any-0", "any-1")
    hashes = [_facet_statements(ch_client, org, key) for key in keys]
    assert all(len(h) == 1 for h in hashes), hashes
    assert len({h for (h,) in hashes}) == 1, hashes
    # An exact-text predicate and every word of the query narrow the count set.
    assert _counted(literal) == {"A": 1, "B": 1}
    assert literal["facet_counts"]["component"]["missing"] == 0
    assert whole["facet_counts"] == literal["facet_counts"]
    assert every["facet_counts"]["component"] == {
        "values": [],
        "other_count": 0,
        "distinct_values": 0,
        "missing": 0,
    }
    assert every["coverage"]["facet_counts_scope"] == "filters"
    # `facet_values` past its ceiling is served at it, and said.
    (applied,) = [a for a in past["applied"] if a["field"] == "facet_values"]
    assert (applied["requested"], applied["served"], applied["setting"]) == (
        2000,
        settings.knowledge_facet_count_max_values,
        "knowledge_facet_count_max_values",
    )
    assert past["facet_counts"] == counts


async def test_a_readers_counts_hold_nothing_it_cannot_read(
    ch_client: Any, gate_open: None
) -> None:
    org, other = unique_org("facet-reach"), unique_org("facet-reach-other")
    # Ann's token names both namespaces, Bob's the first alone; each searches every
    # namespace it reads.
    ann, bob = (NS, OPS), (NS,)
    ask: dict[str, Any] = {"facet_counts": ["component"], "namespace_scope": "all_mine"}
    unknown: dict[str, Any] = {"facets": {"nope": "x"}, "namespace_scope": "all_mine"}
    async with stores():
        await _world(ch_client, org)
        ops = await _world(
            ch_client, org, ns=OPS, profile=OPS_PROFILE, items=OPS_ITEMS, base=OPS_BASE
        )
        a = await _reader_search(org, "ann", ann, **ask)
        b = await _reader_search(org, "bob", bob, **ask)
        with pytest.raises(ValidationError) as a_refused:
            await _reader_search(org, "ann", ann, **unknown)
        with pytest.raises(ValidationError) as b_refused:
            await _reader_search(org, "bob", bob, **unknown)
        # Fifty more items Bob cannot read, and another org's world.
        for n in range(50):
            await _write(ops, OPS_BASE, f"extra-{n}", {"component": ["A"]}, n)
        await _world(ch_client, other)
        await drain()
        a_after = await _reader_search(org, "ann", ann, **ask)
        b_after = await _reader_search(org, "bob", bob, **ask)
    # Bob's counts are Ann's less exactly the items of the namespace only Ann reads.
    assert _counted(b) == {"A": 2, "B": 2}
    assert _counted(a) == {"A": 3, "B": 2, "C": 1}
    assert a["facet_counts"]["component"]["missing"] == b["facet_counts"]["component"]["missing"]
    # The fields an unknown one is refused with are those Bob's namespaces declare.
    assert "escalation" in a_refused.value.extra["declared"]
    assert "escalation" not in b_refused.value.extra["declared"]
    assert b_refused.value.extra["declared"] == [
        "component",
        "opened",
        "points",
        "release",
        "severity",
    ]
    # Items written where Bob cannot read, and in another org, leave his answer as it was.
    assert b_after["facet_counts"] == b["facet_counts"]

    def legs(found: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [(g["leg"], g["state"], g.get("reason")) for g in found["coverage"]["legs"]]

    assert legs(b_after) == legs(b)
    assert b_after["coverage"]["complete"] == b["coverage"]["complete"]
    # Ann counts the fifty, and nothing of the other org.
    assert _counted(a_after) == {"A": 53, "B": 2, "C": 1}


async def test_a_mirrored_copy_counts_for_a_reader_its_list_admits(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy

    # A mirrored copy is served where the server requires auth.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    org = unique_org("facet-mirror")
    async with stores():
        await _world(ch_client, org)
        copy = await _mirrored_copy.install(
            org, NS, "Checkout ticket mirrored.", AccessList(owner="source-owner")
        )
        await get_client().insert(
            "loom.document_facets",
            [
                {
                    "org": org,
                    "namespace": copy.mirror,
                    "field": "component",
                    "value": "C",
                    "source_uri": copy.uri,
                    "value_type": "keyword",
                    "version": 1,
                }
            ],
        )
        owner = await _reader_search(
            org, "source-owner", facet_counts=["component"], fields=["facets"], top_k=10
        )
        other = await _reader_search(org, "someone-else", facet_counts=["component"])
    counted = {v["value"]: v["count"] for v in owner["facet_counts"]["component"]["values"]}
    # The copy's hit, served at its public address, carries the values its mirror holds.
    (hit,) = [h for h in owner["results"] if h["source_uri"] == copy.public_uri]
    assert hit["facets"] == {"component": ["C"]}
    assert counted == {"A": 2, "B": 2, "C": 1}
    # The copy is one more item of the count set, under its home's address.
    assert owner["facet_counts"]["component"]["missing"] == 1
    assert other["facet_counts"]["component"]["values"] == [
        {"value": "A", "count": 2},
        {"value": "B", "count": 2},
    ]
    assert not [leg for leg in owner["coverage"]["legs"] if leg["leg"] == "facet_counts"]


async def test_an_observed_copy_counts_for_a_presenter_its_set_names_while_they_are_fresh(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an observed copy's value is counted for a reader of the collection its
    presenter set does not name, or for the presenter it names once their last complete
    listing aged past the bound, or is not counted for that presenter while it is fresh."""
    from datetime import timedelta

    from server.core.ch import get_client
    from server.knowledge.domain.sources import mirror_uri
    from tests.integration import _observed_copy
    from tests.integration._resources import mirrored_sources_on

    # An observed copy is served where the server requires auth.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    mirrored_sources_on(monkeypatch)
    org, presenter = unique_org("facet-observed"), "ada@example.com"
    bound = int(settings.knowledge_source_acl_stale_seconds)
    async with stores():
        await _world(ch_client, org)
        copy = await _observed_copy.install(org, NS, "Checkout ticket observed.", [presenter])
        await _observed_copy.present(copy, presenter)
        await get_client().insert(
            "loom.document_facets",
            [
                {
                    "org": org,
                    "namespace": copy.mirror,
                    "field": "component",
                    "value": "C",
                    "source_uri": mirror_uri(copy.public_uri, copy.source_id),
                    "value_type": "keyword",
                    "version": 1,
                }
            ],
        )
        fresh = await _reader_search(org, presenter, facet_counts=["component"])
        other = await _reader_search(org, "bob@example.com", facet_counts=["component"])
        stale = datetime.now(UTC) - timedelta(seconds=2 * bound)
        await _observed_copy.present(copy, presenter, last_complete_listing_at=stale)
        lapsed = await _reader_search(org, presenter, facet_counts=["component"])

    def counted(answer: dict[str, Any]) -> dict[str, int]:
        return {v["value"]: v["count"] for v in answer["facet_counts"]["component"]["values"]}

    assert counted(fresh) == {"A": 2, "B": 2, "C": 1}
    assert counted(other) == counted(lapsed) == {"A": 2, "B": 2}
