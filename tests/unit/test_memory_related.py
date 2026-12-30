"""Unit tests for memory.related (entity-overlap recall).

Boundaries we stub:
  - memory_repo.find_related_by_entities  (CH access)
  - memory_repo.get_by_key                 (used to distinguish
                                            source-missing from
                                            source-has-no-entities)
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import request_work


def _source(namespace: str, source_class: str = "asserted") -> dict[str, Any]:
    """The source row as the store reads it: its class, namespace and label columns."""
    return {
        "source_class": source_class,
        "namespace": namespace,
        "label_set_id": 0,
        "reach_removed": [],
    }


def _row(
    *,
    key: str,
    overlap: int,
    shared: list[str],
    mtype: str = "semantic",
    namespace: str = "finance",
) -> dict[str, Any]:
    """A match as the store reads it, with the namespace it is stored in."""
    return {
        "memory_key": key,
        "memory_type": mtype,
        "namespace": namespace,
        "content_excerpt": f"excerpt for {key}",
        "shared_entities": shared,
        "overlap_count": overlap,
    }


@pytest.mark.asyncio
async def test_returns_hits_ranked_by_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    source_entities = ["kafka", "schema-registry", "module-foo"]
    rows = [
        _row(key="bar", overlap=3, shared=["kafka", "schema-registry", "module-foo"]),
        _row(key="baz", overlap=2, shared=["kafka", "schema-registry"]),
        _row(key="qux", overlap=1, shared=["module-foo"]),
    ]

    async def fake_find(
        identity, memory_key, *, top_k, min_overlap, groups=None, ch=None, scope=None
    ):
        assert memory_key == "src"
        assert top_k == 10
        assert min_overlap == 1
        return (source_entities, rows, _source("finance"))

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)

    out = await handle_memory_related(
        MemoryRelatedInput(
            org="clickhouse",
            namespace="finance",
            agent="reviewer",
            memory_key="src",
        )
    )
    assert out.reason == ""
    assert out.source_entities == source_entities
    assert [h.memory_key for h in out.results] == ["bar", "baz", "qux"]
    assert out.results[0].overlap_count == 3
    assert out.results[0].shared_entities == [
        "kafka",
        "schema-registry",
        "module-foo",
    ]


@pytest.mark.asyncio
async def test_source_not_found_returns_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    async def fake_find(*a, **kw):
        # Source missing → repo returns ([], [], {})
        return ([], [], {})

    async def fake_get_by_key(identity, memory_key, *, ch=None, **_kw):
        return None  # confirms row doesn't exist

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)
    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)

    out = await handle_memory_related(
        MemoryRelatedInput(
            org="clickhouse",
            namespace="finance",
            agent="reviewer",
            memory_key="missing",
        )
    )
    assert out.results == []
    assert out.source_entities == []
    assert out.reason == "source_not_found"


@pytest.mark.asyncio
async def test_source_has_no_entities_returns_distinct_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row exists but extractor hasn't tagged it. Distinct reason so
    callers can prompt the operator to enable the extractor instead of
    interpreting the result as 'this memory has no neighbors'."""
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    async def fake_find(*a, **kw):
        return ([], [], _source("finance"))

    async def fake_get_by_key(identity, memory_key, *, ch=None, **_kw):
        # The probed row with the columns the run's record reads of it: its namespace and
        # its label columns (`note_served_rows`), which a found row is noted with.
        return {"namespace": "finance", "label_set_id": 0, "reach_removed": []}

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)
    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)

    with request_work.collect_served() as served:
        out = await handle_memory_related(
            MemoryRelatedInput(
                org="clickhouse",
                namespace="finance",
                agent="reviewer",
                memory_key="src",
            )
        )
    assert out.results == []
    assert out.source_entities == []
    assert out.reason == "source_has_no_entities"
    # The reason says the row exists, so the run's record takes it, with its labels.
    assert served.namespaces == {"finance"}
    assert (served.fallback_shadows, served.fallback_targets) == (set(), set())


@pytest.mark.asyncio
async def test_min_overlap_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """min_overlap > 1 reaches the repo unchanged (the repo enforces
    the threshold inside the SQL); we only verify the wire-to-repo
    plumbing here."""
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    seen = {}

    async def fake_find(
        identity, memory_key, *, top_k, min_overlap, groups=None, ch=None, scope=None
    ):
        seen["top_k"] = top_k
        seen["min_overlap"] = min_overlap
        return (["kafka"], [_row(key="bar", overlap=2, shared=["kafka", "x"])], _source("finance"))

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)

    out = await handle_memory_related(
        MemoryRelatedInput(
            org="clickhouse",
            namespace="finance",
            agent="reviewer",
            memory_key="src",
            top_k=5,
            min_overlap=2,
        )
    )
    assert seen["top_k"] == 5
    assert seen["min_overlap"] == 2
    assert len(out.results) == 1


@pytest.mark.asyncio
async def test_empty_namespace_returns_empty_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source has entities but nothing else in the namespace overlaps —
    valid result, distinct from the precondition-failure paths
    (no reason code; just an empty hit list)."""
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    async def fake_find(*a, **kw):
        return (["kafka"], [], _source("finance"))

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)

    out = await handle_memory_related(
        MemoryRelatedInput(
            org="clickhouse",
            namespace="finance",
            agent="reviewer",
            memory_key="src",
        )
    )
    assert out.results == []
    assert out.source_entities == ["kafka"]
    assert out.reason == ""  # not a precondition failure


@pytest.mark.asyncio
async def test_operation_registered_with_viewer_role() -> None:
    """memory.related is read-side; VIEWER must be able to call it."""
    from server.memory.api.ops_memory import OPERATIONS
    from server.operations.base import Role

    op = next(o for o in OPERATIONS if o.name == "memory.related")
    assert op.required_role == Role.VIEWER
    assert op.idempotent is True
    assert op.audit is False


@pytest.mark.asyncio
async def test_a_cluster_counts_once_and_a_hidden_entity_shares_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source names `tom` and `thomas`, which the map joins, and `misc`, which a
    person hides: the scan gets one group for the cluster, with its other stored name,
    and none for `misc`. Fails when each name is its own group or `misc` is matched."""
    from datetime import UTC, datetime

    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app import identity as identity_app
    from server.memory.app.dedup import handle_memory_related
    from server.memory.domain.entity_identity import (
        Decision,
        Facts,
        MapRow,
        clusters,
        decisions,
    )

    hide = Decision("d1", "not_entity", "misc", "", "", "admin", datetime(2026, 1, 1, tzinfo=UTC))
    facts = Facts(
        forward={"tom": MapRow("tom", "thomas"), "tommy": MapRow("tommy", "thomas")},
        decisions=decisions([hide]),
    )
    names = ["misc", "thomas", "tom", "tommy"]

    async def fake_resolve(org, namespace, asked, **_kw):
        return identity_app.EntityIdentity(
            org,
            namespace,
            asked=tuple(asked),
            facts=facts,
            by_name=clusters(facts, names),
            read=frozenset(names),
        )

    seen: dict[str, Any] = {}

    async def fake_find(identity, memory_key, *, top_k, min_overlap, groups, ch=None, scope=None):
        seen["groups"] = await groups(["tom", "thomas", "misc"])
        return (
            ["tom", "thomas", "misc"],
            [_row(key="bar", overlap=1, shared=["tommy"], namespace="n")],
            _source("n"),
        )

    monkeypatch.setattr(identity_app, "resolve", fake_resolve)
    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)
    out = await handle_memory_related(
        MemoryRelatedInput(org="o", namespace="n", agent="a", memory_key="src")
    )
    [group] = seen["groups"]
    # `thoma`: the spelling an older canonical form stored `thomas` in
    assert set(group) == {"tom", "thomas", "thoma", "tommy"}
    hidden = {e.asked for e in out.identity or [] if e.hidden}
    assert hidden == {"misc"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "served"), [("asserted", ""), ("external", "external"), ("", "imported")]
)
async def test_related_names_the_class_of_the_source_and_of_each_hit(
    monkeypatch: pytest.MonkeyPatch, source: str, served: str
) -> None:
    """The source and each hit name their copied class, a missing one read as copied, and
    none when written in Loom, whatever the source's class."""
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    rows = [
        {**_row(key=f"k{i}", overlap=1, shared=["kafka"], namespace="n"), "source_class": cls}
        for i, cls in enumerate(["asserted", "imported", "external", ""])
    ]

    async def fake_find(*a, **kw):
        return (["kafka"], rows, _source("n", source))

    monkeypatch.setattr(memory_repo, "find_related_by_entities", fake_find)
    out = await handle_memory_related(
        MemoryRelatedInput(org="o", namespace="n", agent="a", memory_key="src")
    )
    assert out.source_class == served
    assert [h.source_class for h in out.results] == ["", "imported", "external", "imported"]
