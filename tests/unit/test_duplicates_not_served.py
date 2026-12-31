"""Duplicates are not served: the search predicate, the
truth-read pool trim with canonical substitution, memory.list's skip,
memory.get's `canonical_key`, and memory.dedup_collapse's mirror repair.
Payloads stay byte-identical when nothing was hidden."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput, MemoryListInput
from server.memory.api.models_graph import MemoryDedupCollapseInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import served_duplicates as sd
from server.memory.domain.search_types import RowKey
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store.dedup import CanonicalRow, DuplicatePair, DuplicateStatus
from server.memory.store.rows import MemoryRow
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

# ---------------------------------------------------------------- predicate


def test_served_status_hides_duplicates_by_default_and_restores_them_on_request() -> None:
    assert served_status_sql(alias="e") == "e.status IN ('active', 'conflicted')"
    assert served_status_sql() == "status IN ('active', 'conflicted')"
    assert served_status_sql(alias="e", include_duplicates=True) == (
        "e.status IN ('active', 'duplicate', 'conflicted')"
    )


def test_build_where_carries_the_flag_from_the_search_query() -> None:
    from server.memory.domain.search_sql import _build_where
    from server.memory.domain.search_types import SearchQuery

    def q(**kw: Any) -> SearchQuery:
        return SearchQuery(
            org="o",
            namespace="n",
            scope="private",
            agent="a",
            embedding_model="m",
            query_vec=[0.1],
            top_k=5,
            **kw,
        )

    where, _ = _build_where(q())
    assert "e.status IN ('active', 'conflicted')" in where
    where, _ = _build_where(q(include_duplicates=True))
    assert "e.status IN ('active', 'duplicate', 'conflicted')" in where


def test_hide_duplicates_follows_the_call() -> None:
    assert sd.hide_duplicates(SimpleNamespace(include_duplicates=False)) is True
    assert sd.hide_duplicates(SimpleNamespace()) is True
    assert sd.hide_duplicates(SimpleNamespace(include_duplicates=True)) is False


# ---------------------------------------------------------------- search pool


def _hit(
    key: str,
    *,
    rank: float,
    source: str = "fact",
    ns: str = "",
    tags: Any = None,
    session: str = "s1",
    who: tuple[str, str, str] | None = ("a", "-", "s1"),  # a fact leg names its row
) -> Any:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"about {key}",
        distance=1 - rank,
        similarity=rank,
        rank_score=rank,
        source=source,
        status="active",
        namespace=ns,
        tags=tags,
        session_id=session,
    )
    hit._row_identity = who
    return hit


def _ctx(hits: list[Any], **input_kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {"org": "o", "namespace": "ns", "agent": "a", "query": "q", "top_k": 3}
    base.update(input_kw)
    return SimpleNamespace(input=MemorySearchInput(**base), all_hits=list(hits), actual_work={})


_StatusRead = Callable[..., Awaitable[list[DuplicateStatus]]]


@pytest.fixture(params=["clickhouse", "postgres"])
def status_read(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[_StatusRead], None]]:
    """Runs the test under each storage authority. `status_read(fake)` installs `fake` as
    that authority's status read; the test fails if the other authority's read is called."""
    from server.memory import store as memory_repo
    from server.memory.store import pg_memory
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", request.param)
    readers = {
        "clickhouse": (memory_repo, "status_by_rows"),
        "postgres": (pg_memory, "duplicate_status"),
    }
    stray: list[str] = []

    async def other(*a: Any, **kw: Any) -> list[DuplicateStatus]:
        stray.append(request.param)
        raise RuntimeError("the other authority's status read")

    for name, (module, attr) in readers.items():
        if name != request.param:
            monkeypatch.setattr(module, attr, other)
    module, attr = readers[request.param]
    yield lambda fake: monkeypatch.setattr(module, attr, fake)
    assert stray == [], "the duplicate step read the other authority's status"


@pytest.fixture
def truth(
    monkeypatch: pytest.MonkeyPatch, status_read: Callable[[_StatusRead], None]
) -> SimpleNamespace:
    """Fake authority truth: status per key and the canonical rows."""
    from server.memory import store as memory_repo

    env = SimpleNamespace(status={}, canon={}, status_calls=0, canon_calls=0)

    async def read_status(
        org: str, rows: list[tuple[str, ...]], *, scope: Any = None, ch: Any = None
    ) -> list[DuplicateStatus]:
        env.status_calls += 1
        # as loom.memory: a key named without its row's session matches no stored row
        return [
            _status(row, **env.status[row.memory_key])
            for row in rows
            if row.memory_key in env.status and row.session_id == "s1"
        ]

    async def canonical_rows_by_ids(
        org: str, nss: list[str], ids: list[str], *, scope: Any = None, ch: Any = None
    ) -> list[CanonicalRow]:
        env.canon_calls += 1
        return [
            CanonicalRow.from_row(x)
            for x in [
                dict(env.canon[i], namespace=nss[0], canonical_id=i) for i in ids if i in env.canon
            ]
        ]

    status_read(read_status)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonical_rows_by_ids)
    return env


def _status(row: tuple[str, ...], **fields: Any) -> DuplicateStatus:
    names = ("namespace", "agent", "user_id", "session_id", "memory_key")
    return DuplicateStatus.from_row({**dict(zip(names, row, strict=True)), **fields})


def _dup(cid: str) -> dict[str, Any]:
    return {"row_status": "duplicate", "canonical_id": cid}


_ACTIVE = {"row_status": "active", "canonical_id": ""}


def _canon(key: str, value: Any = "the canonical text") -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_type": "semantic",
        "agent": "a",
        "value": json.dumps(value),
        "tags": ["kind:lesson"],
        "version": 7,
        "session_id": "s1",
        "user_id": "-",
        "source_class": "asserted",
        "created_at": "2026-09-01 00:00:00",
        "valid_at": "1970-01-01 00:00:00",
    }


@pytest.mark.asyncio
async def test_duplicate_is_replaced_by_its_canonical_in_its_slot(truth: SimpleNamespace) -> None:
    truth.status = {
        "dup_a": _dup("c-1"),
        "b": _ACTIVE,
    }
    truth.canon = {"c-1": _canon("canon_a")}
    ctx = _ctx(
        [_hit("dup_a", rank=0.9), _hit("b", rank=0.8), _hit("chunk:x", rank=0.7, source="chunk")]
    )
    await sd.hide_pool_duplicates(ctx)
    keys = [h.memory_key for h in ctx.all_hits]
    assert keys == ["canon_a", "b", "chunk:x"]
    seated = ctx.all_hits[0]
    assert (
        seated.resolved_from == "dup_a" and seated.rank_score == 0.9 and seated.status == "active"
    )
    # the excerpt is built the way the canonical's own embedding row was: value first, key suffix
    assert seated.content_excerpt == '"the canonical text" (#canon_a)' and seated.version == 7
    assert seated.valid_at == "" and seated.tags is None  # tags stay off the wire when not asked
    assert ctx.actual_work == {"duplicates_hidden": 1, "duplicates_resolved": 1}
    assert truth.status_calls == 1 and truth.canon_calls == 1


@pytest.mark.asyncio
async def test_a_canonical_cannot_inherit_a_verified_phrase(truth: SimpleNamespace) -> None:
    from server.memory.app.search.ranking import _apply_global_fusion, _pin_identifiers

    truth.status = {"dup_a": _dup("c-1"), "b": _ACTIVE}
    truth.canon = {"c-1": _canon("canon_a")}
    hit = _hit("dup_a", rank=0.13)
    hit.verified = True
    hit.content_excerpt = "For a spike in inbound logs, compare the tables."
    ctx = _ctx([_hit("b", rank=0.7), hit], query="spike in inbound logs")
    _apply_global_fusion(ctx)
    _pin_identifiers(ctx)
    assert ctx.all_hits[0].score_components["named_match"] == 1.0
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["b", "canon_a"]
    seated = ctx.all_hits[1]
    assert seated.rank_score == pytest.approx(0.13)
    assert seated.score_components["rank_score"] == pytest.approx(seated.rank_score)
    assert "identifier_lift" not in seated.score_components
    assert seated.memory_key == "canon_a" and not seated.verified
    assert "named_match" not in seated.score_components
    assert "identifier_match" not in seated.score_components
    assert "named_match" in hit.score_components


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("similarity", "noise", "k"),
    [
        (0.12, "", 1),
        (0.31, "", 1),
        (0.65, "", 1),
        (0.90, "canonical", 1),
        (0.90, "canonical", 2),
        (0.90, "copy", 1),
        (0.90, "copy", 2),
        (0.90, "both", 1),
        (0.90, "both", 2),
    ],
)
async def test_a_substitute_uses_its_own_tags_and_relevance_at_the_cutoff(
    monkeypatch: pytest.MonkeyPatch, truth: SimpleNamespace, similarity: float, noise: str, k: int
) -> None:
    from unittest.mock import AsyncMock

    from server.memory.app.loom_search import fanout
    from server.memory.app.search import handle_memory_search, handler, overlay, pg_validation
    from server.memory.domain.search_types import SearchHit
    from tests.unit._memory_search_pkg import patch_handler_name
    from tests.unit._search_plan import search_plan
    from tests.unit.memory_search_fakes import install_search_fakes

    key = "accounts/review"
    env = install_search_fakes(monkeypatch)

    # The index holds the current versions in this fixture.
    async def fresh(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        return [False] * len(hits)

    monkeypatch.setattr(overlay, "admit", AsyncMock(return_value=({}, False)))
    monkeypatch.setattr(pg_validation, "stale_flags", fresh)
    truth.status = {key: _dup("c-1")}
    truth.canon = {"c-1": _canon("canonical", "Inspect the payment journal first.")}

    def tags(name: str) -> list[str]:
        noisy = (name == key and noise in ("copy", "both")) or (
            name == "canonical" and noise in ("canonical", "both")
        )
        return ["noise"] if noisy else []

    truth.canon["c-1"]["tags"] = tags("canonical")
    env.hits_by_ns["ns"] = [
        SearchHit(
            memory_key=name,
            memory_type="semantic",
            content_excerpt=text,
            distance=1 - score,
            rank_score=score - (1000 if tags(name) else 0),
            version=1,
            identity=("a", "-", "s1"),
            session_id="s1",
            content_sha256=name,
            tags=tags(name),
            status="active",
        )
        for name, text, score in [
            ("guide", "Review payment history before the reconciliation step.", 0.75),
            (key, "A second copy of the instructions.", similarity),
        ]
    ]

    async def heads(keys: Any) -> dict[Any, Any]:
        return {
            k: {
                "version": 7 if k[-1] == "canonical" else 1,
                "status": "active",
                "tags": tags(k[-1]),
            }
            for k in keys
        }

    credited: list[str] = []

    async def touch(ctx: Any, decision: Any) -> None:
        credited.extend(h.memory_key for h in ctx.final_hits)

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    plan = await search_plan(org="o", namespace="ns", query=key, top_k=k)
    request = fanout._memory_input(plan)
    if noise:
        request.demote_tags = ["noise"]
    response = await handle_memory_search(request)
    assert truth.canon_calls >= 1
    answer = fanout._served_memory(plan, fanout._searched("memory", response))
    expected = ["canonical", "guide"] if noise == "copy" else ["guide", "canonical"]
    assert [hit.memory_key for hit in response.results] == expected[:k]
    assert [r["memory_key"] for r in answer.section["results"]] == expected[:k]
    assert credited == expected[:k]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_fields", "canonical"),
    [
        ({"exclude_keys": ["canonical"]}, {}),
        ({"user_id": "u"}, {}),
        ({"session_id": "s1"}, {"session_id": "different"}),
        ({"session_ids": ["s1", "s2"]}, {"session_id": "s3"}),
        ({"memory_type": "semantic"}, {"memory_type": "procedural"}),
        ({}, {"memory_type": "reflection"}),
        ({"agent": "a"}, {"agent": "b"}),
        ({"run_id": "run-x"}, {"run_id": "run-y"}),
    ],
)
async def test_the_canonical_must_match_the_search(
    truth: SimpleNamespace,
    request_fields: dict[str, Any],
    canonical: dict[str, str],
) -> None:
    truth.status = {"dup_a": _dup("c-1"), "keep": _ACTIVE}
    truth.canon = {"c-1": {**_canon("canonical"), **canonical}}
    ctx = _ctx([_hit("dup_a", rank=0.9), _hit("keep", rank=0.7)], **request_fields)
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["keep"]
    assert ctx.actual_work["duplicates_hidden"] == 1
    assert ctx.actual_work["duplicates_resolved"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["live", "rescinded", "missing", "soft", "unavailable"])
async def test_check_the_canonical_category_in_its_own_namespace(
    monkeypatch: pytest.MonkeyPatch, truth: SimpleNamespace, link: str
) -> None:
    from server.memory.store import categories

    truth.status = {"dup_a": _dup("c-1")}
    truth.canon = {"c-1": {**_canon("canonical"), "run_id": "r"}}
    calls = []

    async def registered(org: str, namespace: str, names: list[str]) -> dict[str, str]:
        calls.append((org, namespace, names))
        if link == "unavailable":
            raise TimeoutError
        return {"reports": "c"} if link != "missing" else {}

    async def links(org: str, ns: str, keys: list[str]) -> dict[tuple[str, str], bool]:
        return {(k, "c"): link == "live" and ns == "other" for k in keys}

    monkeypatch.setattr(categories, "registered_ids", registered)
    monkeypatch.setattr(categories, "link_states", links)
    ctx = _ctx(
        [_hit("dup_a", rank=0.9, ns="other")],
        run_id="r",
        session_id="s1",
        user_id="-",
        memory_type="semantic",
        agent="*",
        category="reports",
        category_soft=link == "soft",
    )
    await sd.hide_pool_duplicates(ctx)
    assert calls == ([] if link == "soft" else [("o", "other", ["reports"])])
    assert [h.memory_key for h in ctx.all_hits] == (
        ["canonical"] if link in {"live", "soft"} else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [False, True])
async def test_a_duplicate_read_by_path_only_cannot_restore_an_excluded_key(
    truth: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, excluded: bool
) -> None:
    from unittest.mock import AsyncMock

    from server.memory.app.search import handler, key_match, overlay, pg_validation
    from tests.unit._memory_search_pkg import patch_handler_name
    from tests.unit.memory_search_fakes import install_search_fakes

    key = "accounts/review"
    env = install_search_fakes(monkeypatch)
    env.hits_by_ns["ns"] = []

    async def fresh(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        return [False] * len(hits)

    async def heads(keys: Any) -> dict[Any, Any]:
        return {k: {"version": 7, "status": "active", "tags": ["speaker:author"]} for k in keys}

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "agent": "a",
                "user_id": "-",
                "session_id": "s1",
                "version": 1,
                "status": "active",
                "similarity": 0.81,
                "tags": ["speaker:writer", "about:other"],
                "temporal_anchor": "2024-04-06",
                "temporal_confidence": 0.61,
                "source_resource_id": "discarded-source",
                "content_excerpt": "A second copy of the instructions.",
            }
        ]

    monkeypatch.setattr(overlay, "admit", AsyncMock(return_value=({}, False)))
    monkeypatch.setattr(pg_validation, "stale_flags", fresh)
    monkeypatch.setattr(key_match, "_named_rows", read)
    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    truth.status = {key: _dup("c-1")}
    truth.canon = {
        "c-1": {
            **_canon("canonical", "We inspected the payment journal yesterday."),
            "tags": ["speaker:author"],
            "temporal_anchor": "2025-04-06 02:00:00",
            "temporal_confidence": 0.98,
            "source_resource_id": "canonical-source",
        }
    }
    out = await handler.handle_memory_search_op(
        MemorySearchInput(
            org="o",
            namespace="ns",
            agent="a",
            query=key,
            top_k=2,
            include_tags=True,
            exclude_keys=["canonical" if excluded else "other"],
        )
    )
    assert truth.canon_calls
    assert [h.memory_key for h in out.results] == ([] if excluded else ["canonical"])
    if not excluded:
        (hit,) = out.results
        assert hit.tags == ["speaker:author"]
        assert hit.speaker == "author"
        assert not hit.about_other
        assert hit.source_resource_id == "canonical-source"
        assert hit.temporal_anchor == "2025-04-06 02:00:00"
        assert hit.temporal_confidence == pytest.approx(0.98)


@pytest.mark.asyncio
async def test_a_seated_canonical_carries_its_own_content_hash(
    truth: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seated canonical carries its own content hash, so the served-window check, which
    keeps a hit only when the head holds the body it served, keeps it."""
    from server.memory.app.search import guidance

    dup_sha, canon_sha = "a" * 64, "b" * 64
    truth.status = {"dup_a": _dup("c-1")}
    truth.canon = {"c-1": dict(_canon("canon_a"), content_sha256=canon_sha)}
    head = {
        "version": 7,
        "status": "active",
        "source_class": "asserted",
        "verified_by": "human:reviewer",
        "verified_sha256": canon_sha,
        "content_sha256": canon_sha,
        "tags": [],
        "files": [],
    }

    seen: list[list[tuple[str, ...]]] = []

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        # an assert here would be swallowed by the guidance read's broad except
        seen.append(keys)
        return {keys[0]: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    dup = _hit("dup_a", rank=0.9)
    dup._row_content_sha256 = dup_sha
    ctx = _ctx([dup])
    await sd.hide_pool_duplicates(ctx)
    kept = await guidance.attach_search_guidance(ctx.input, ctx.all_hits)
    assert seen == [[("o", "ns", "a", "-", "s1", "canon_a")]]
    assert [h.memory_key for h in kept] == ["canon_a"]
    assert kept[0].use_guidance is not None and kept[0].use_guidance.review == "human"


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_canonical_read_carries_the_attestation_of_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under ClickHouse the canonical read selects the row's attestation with its content
    hash, the FixedString one read as the text the attested String hash is, so the seat
    names whether the attestation binds the canonical's text. Fails when the statement
    leaves the attestation out: every seated canonical is then named unattested."""
    from server.core import pg
    from server.memory.domain.trust import attests
    from server.memory.store import dedup

    monkeypatch.setattr(pg, "enabled", lambda: False)
    sha, mid = "a" * 64, "00000000-0000-4000-8000-000000000001"
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, source_class, content_sha256, "
        f"verified_by, verified_sha256) VALUES ('o', 'n', 'a', '-', 's1', 'canon_a', '{mid}', "
        f"'semantic', 'the canonical text', 3, 'active', 'external', '{sha}', 'human:r', "
        f"'{sha}')",
    )
    (row,) = await dedup.canonical_rows_by_ids("o", ["n"], [mid], scope=WHOLE_NAMESPACE, ch=ch)
    assert (row.verified_by, row.verified_sha256, row.content_sha256) == ("human:r", sha, sha)
    assert attests(row.verified_by, row.verified_sha256, row.content_sha256)


@pytest.mark.asyncio
async def test_duplicate_whose_canonical_is_already_in_the_pool_is_dropped(
    truth: SimpleNamespace,
) -> None:
    truth.status = {
        "dup_a": _dup("c-1"),
        "canon_a": _ACTIVE,
    }
    truth.canon = {"c-1": _canon("canon_a")}
    ctx = _ctx(
        [
            _hit("canon_a", rank=0.95, who=("a", "-", "s1")),
            _hit("dup_a", rank=0.9),
            _hit("z", rank=0.5),
        ]
    )
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["canon_a", "z"]
    assert ctx.all_hits[0].resolved_from is None
    assert ctx.actual_work == {"duplicates_hidden": 1, "duplicates_resolved": 0}


@pytest.mark.asyncio
async def test_two_duplicates_of_one_canonical_seat_it_once(truth: SimpleNamespace) -> None:
    truth.status = {"dup_a": _dup("c-1"), "dup_b": _dup("c-1")}
    truth.canon = {"c-1": _canon("canon_a")}
    ctx = _ctx([_hit("dup_a", rank=0.9), _hit("dup_b", rank=0.8)])
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["canon_a"]
    assert ctx.all_hits[0].resolved_from == "dup_a"


@pytest.mark.asyncio
async def test_duplicate_with_no_live_canonical_is_hidden_without_substitute(
    truth: SimpleNamespace,
) -> None:
    truth.status = {"dup_a": _dup("gone")}
    ctx = _ctx([_hit("dup_a", rank=0.9), _hit("b", rank=0.8)])
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["b"]
    assert ctx.actual_work == {"duplicates_hidden": 1, "duplicates_resolved": 0}


@pytest.mark.asyncio
async def test_an_active_row_is_served(truth: SimpleNamespace) -> None:
    truth.status = {"k": _ACTIVE}
    ctx = _ctx([_hit("k", rank=0.9)])
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["k"] and ctx.actual_work == {}
    assert truth.canon_calls == 0


@pytest.mark.asyncio
async def test_include_duplicates_and_failures(
    truth: SimpleNamespace, status_read: Callable[[_StatusRead], None]
) -> None:
    truth.status = {"dup_a": _dup("c-1")}
    truth.canon = {"c-1": _canon("canon_a")}
    # include_duplicates: the pool is untouched and the truth is never read.
    ctx = _ctx([_hit("dup_a", rank=0.9)], include_duplicates=True)
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["dup_a"] and truth.status_calls == 0
    # a failed truth read leaves the pool as ranked, and the response says so.
    from server.observability import degradations

    async def boom(*a: Any, **kw: Any) -> list[DuplicateStatus]:
        raise RuntimeError("store down")

    status_read(boom)
    degradations.begin()
    ctx = _ctx([_hit("dup_a", rank=0.9)])
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["dup_a"] and ctx.actual_work == {}
    assert degradations.current() == ["memory.search: duplicates_unhidden (RuntimeError)"]


@pytest.mark.asyncio
async def test_cross_namespace_pool_keys_the_truth_per_namespace(
    truth: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    status_read: Callable[[_StatusRead], None],
) -> None:
    from server.memory import store as memory_repo

    async def read_status(
        org: str, rows: list[tuple[str, ...]], *, scope: Any = None, ch: Any = None
    ) -> list[DuplicateStatus]:
        assert sorted({row[0] for row in rows}) == ["ns", "other"]
        return [_status(row, **_dup("c-9")) for row in rows if row[0] == "other"]

    async def canonical_rows_by_ids(
        org: str, nss: list[str], ids: list[str], *, scope: Any = None, ch: Any = None
    ) -> list[CanonicalRow]:
        assert nss == ["other"] and ids == ["c-9"]
        return [
            CanonicalRow.from_row(x)
            for x in [dict(_canon("canon_k"), namespace="other", canonical_id="c-9")]
        ]

    status_read(read_status)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonical_rows_by_ids)
    ctx = _ctx([_hit("k", rank=0.9, ns="other"), _hit("k", rank=0.8, ns="ns")])
    await sd.hide_pool_duplicates(ctx)
    assert [(h.namespace, h.memory_key) for h in ctx.all_hits] == [
        ("other", "canon_k"),
        ("ns", "k"),
    ]


def test_resolved_from_is_absent_from_the_payload_unless_seated() -> None:
    plain = _hit("a", rank=0.5).model_dump()
    assert "resolved_from" not in plain
    seated = _hit("a", rank=0.5).model_copy(update={"resolved_from": "d"}).model_dump()
    assert seated["resolved_from"] == "d"
    assert MemorySearchInput(org="o", namespace="n", query="q").include_duplicates is False


# ---------------------------------------------------------------- memory.list


@pytest.mark.asyncio
async def test_list_skips_duplicates_by_default_on_both_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import query as q

    seen: dict[str, Any] = {}

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        seen["list"] = kw
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen.setdefault("count", []).append(kw)
        return 0

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:  # The watermark read
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(q, "_record_read_exposure", lambda *a, **k: None)
    await q.handle_memory_list(MemoryListInput(org="o", namespace="n", agent="a"))
    assert seen["list"]["include_duplicates"] is False
    assert all(c["include_duplicates"] is False for c in seen["count"])
    await q.handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="a", include_duplicates=True)
    )
    assert seen["list"]["include_duplicates"] is True

    # score path: the predicate is in the statement itself.
    sqls: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict]:
            sqls.append(sql)
            return []

        async def query_one(self, sql: str, params: Any = None) -> dict:
            sqls.append(sql)
            return {"n": 0}

    monkeypatch.setattr(q, "get_client", lambda: _CH())
    await q.handle_memory_list(MemoryListInput(org="o", namespace="n", agent="a", sort_by="score"))
    assert all("status != 'duplicate'" in s for s in sqls)
    sqls.clear()
    await q.handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="a", sort_by="score", include_duplicates=True)
    )
    assert not any("status != 'duplicate'" in s for s in sqls)


@pytest.mark.asyncio
async def test_repo_list_and_count_carry_the_predicate_only_when_asked() -> None:
    from server.memory import store as memory_repo

    sqls: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict]:
            sqls.append(sql)
            return []

        async def query_one(self, sql: str, params: Any = None) -> dict:
            sqls.append(sql)
            return {"n": 0}

    ident = memory_repo.Identity(org="o", namespace="n", agent="a", user_id="-", session_id="-")
    await memory_repo.list_by_namespace(ident, ch=_CH(), scope=WHOLE_NAMESPACE)
    await memory_repo.count_by_namespace(ident, ch=_CH(), scope=WHOLE_NAMESPACE)
    assert not any("duplicate" in s for s in sqls), "other callers' statements are unchanged"
    sqls.clear()
    await memory_repo.list_by_namespace(
        ident, ch=_CH(), include_duplicates=False, scope=WHOLE_NAMESPACE
    )
    await memory_repo.count_by_namespace(
        ident, ch=_CH(), include_duplicates=False, scope=WHOLE_NAMESPACE
    )
    assert all("status != 'duplicate'" in s for s in sqls)


# ---------------------------------------------------------------- memory.get / bulk_get


def _row(status: str = "active", duplicate_of: str = "") -> MemoryRow:
    now = datetime(2026, 9, 12, tzinfo=UTC)
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        value={"t": 1},
        memory_type="semantic",
        confidence=1.0,
        version=3,
        created_at=now,
        updated_at=now,
        expires_at=None,
        pinned=False,
        status=status,
        duplicate_of=duplicate_of,
    )


@pytest.fixture
def get_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from server.memory import store as memory_repo

    e = SimpleNamespace(row=_row(), canon={}, canon_calls=0)

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        return e.row

    async def get_many_by_keys(identity: Any, keys: list[str], **kw: Any) -> list[Any]:
        return [e.row]

    async def canonical_rows_by_ids(
        org: str, nss: list[str], ids: list[str], *, scope: Any = None, ch: Any = None
    ) -> list[CanonicalRow]:
        e.canon_calls += 1
        return [
            CanonicalRow.from_row(x)
            for x in [
                {"namespace": nss[0], "canonical_id": i, "memory_key": e.canon[i]}
                for i in ids
                if i in e.canon
            ]
        ]

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", get_many_by_keys)

    async def no_usage(rows: list[Any], **kw: Any) -> list[Any]:
        return rows

    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonical_rows_by_ids)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", no_usage)
    monkeypatch.setattr("server.memory.app.query._record_read_exposure", lambda *a, **k: None)
    return e


@pytest.mark.asyncio
async def test_get_names_the_canonical_of_a_duplicate_and_nothing_else(
    get_env: SimpleNamespace,
) -> None:
    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.app import handlers as mem
    from server.memory.app.query import handle_memory_bulk_get

    inp = MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    out = await mem.handle_memory_get(inp)
    assert out.status == "active" and "canonical_key" not in out.model_dump()
    assert get_env.canon_calls == 0

    get_env.row = _row("duplicate", "c-1")
    get_env.canon = {"c-1": "canon_k"}
    out = await mem.handle_memory_get(inp)
    assert out.model_dump()["canonical_key"] == "canon_k" and out.value == {"t": 1}
    bulk = await handle_memory_bulk_get(
        MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["k"])
    )
    assert bulk.results["k"].canonical_key == "canon_k"

    get_env.canon = {}  # canonical gone: the field says so with ""
    out = await mem.handle_memory_get(inp)
    assert out.model_dump()["canonical_key"] == ""


def test_get_output_payload_is_unchanged_when_the_key_is_unset() -> None:
    assert "canonical_key" not in MemoryGetOutput(found=True).model_dump()
    assert "canonical_key" not in json.loads(MemoryGetOutput(found=False).model_dump_json())


# ---------------------------------------------------------------- memory.dedup_collapse


@pytest.fixture
def collapse_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from server.memory import store as memory_repo

    e = SimpleNamespace(pairs=[], canon={}, mirror=[], restamped=[], prefix=None)

    async def find_duplicate_pairs(
        org: str, ns: str, *, key_prefix: str = "", limit: int = 500, ch: Any = None
    ) -> list[DuplicatePair]:
        e.prefix = key_prefix
        return [
            DuplicatePair.from_row(x)
            for x in [p for p in e.pairs if p["memory_key"].startswith(key_prefix)][:limit]
        ]

    async def canonical_rows_by_ids(
        org: str, nss: list[str], ids: list[str], *, scope: Any = None, ch: Any = None
    ) -> list[CanonicalRow]:
        return [
            CanonicalRow.from_row(x)
            for x in [
                {"namespace": ns, "canonical_id": i, "memory_key": e.canon[i]}
                for ns in nss
                for i in ids
                if i in e.canon
            ]
        ]

    async def embedding_mirror_for_keys(
        org: str, ns: str, keys: list[str], *, ch: Any = None
    ) -> list[dict]:
        return [r for r in e.mirror if r["namespace"] == ns and r["memory_key"] in keys]

    async def restamp_embedding_rows(
        rows: list[dict], *, status: str, version: int, ch: Any = None
    ) -> int:
        e.restamped.extend((r["memory_key"], status) for r in rows)
        return len(rows)

    monkeypatch.setattr(memory_repo, "find_duplicate_pairs", find_duplicate_pairs)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonical_rows_by_ids)
    monkeypatch.setattr(memory_repo, "embedding_mirror_for_keys", embedding_mirror_for_keys)
    monkeypatch.setattr(memory_repo, "restamp_embedding_rows", restamp_embedding_rows)
    return e


def _pair(key: str, cid: str, session: str = "-") -> dict[str, Any]:
    return {
        "memory_id": f"id-{key}",
        "namespace": "n",
        "memory_key": key,
        "agent": "a",
        "user_id": "-",
        "session_id": session,
        "duplicate_of": cid,
    }


def _mirror(key: str, status: str, session: str = "-") -> dict[str, Any]:
    return {
        "namespace": "n",
        "memory_key": key,
        "agent": "a",
        "user_id": "-",
        "session_id": session,
        "status": status,
    }


@pytest.mark.asyncio
async def test_collapse_counts_pairs_orphans_and_stale_mirror_rows_and_writes_only_when_asked(
    collapse_env: SimpleNamespace,
) -> None:
    from server.memory.app.dedup import handle_memory_dedup_collapse

    collapse_env.pairs = [
        _pair("lesson_a", "c-1"),
        _pair("lesson_b", "c-2"),
        _pair("finding_c", "gone"),
    ]
    collapse_env.canon = {"c-1": "lesson_x", "c-2": "lesson_y"}
    collapse_env.mirror = [
        _mirror("lesson_a", "active"),  # stale: the truth says duplicate
        _mirror("lesson_b", "duplicate"),  # already right
        _mirror(
            "lesson_b", "active", session="s2"
        ),  # another identity's row under the key: not ours
    ]
    out = await handle_memory_dedup_collapse(MemoryDedupCollapseInput(org="o", namespace="n"))
    assert (out.pairs, out.canonical_live, out.orphans, out.mirror_stale, out.restamped) == (
        3,
        2,
        1,
        1,
        0,
    )
    assert out.dry_run is True and collapse_env.restamped == []
    assert [(p.duplicate_key, p.canonical_key) for p in out.sample] == [
        ("lesson_a", "lesson_x"),
        ("lesson_b", "lesson_y"),
    ]

    out = await handle_memory_dedup_collapse(
        MemoryDedupCollapseInput(org="o", namespace="n", dry_run=False)
    )
    assert out.restamped == 1 and collapse_env.restamped == [("lesson_a", "duplicate")]

    out = await handle_memory_dedup_collapse(
        MemoryDedupCollapseInput(org="o", namespace="n", prefix="finding_")
    )
    assert collapse_env.prefix == "finding_" and (out.pairs, out.orphans) == (1, 1)


_SHADOW = "n~derived"
_READ_SET, _HIDDEN_SET = 7, 9
_CANON_ID, _SHARED_ID, _BOTH_ID, _TWICE_ID = (
    f"00000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3, 4)
)
_DUP = {"duplicate_of": _CANON_ID}


def _stored(table: str, ns: str, key: str, status: str, agent: str = "a", **cols: Any) -> str:
    """One row of `table` under identity (`agent`, '-', '-') at version 1."""
    names = ["org", "namespace", "agent", "user_id", "session_id", "memory_key", "status"]
    values = ["o", ns, agent, "-", "-", key, status]
    for name, value in cols.items():
        names.append(name)
        values.append(value)
    rendered = ", ".join(f"'{v}'" if isinstance(v, str) else str(v) for v in values)
    return f"INSERT INTO loom.{table} ({', '.join(names)}, version) VALUES ({rendered}, 1)"


def _memory(ns: str, key: str, status: str, **cols: Any) -> str:
    return _stored("memory", ns, key, status, memory_type="semantic", **cols)


def _document(
    ns: str,
    key: str,
    label: int = 0,
    model: str = "m",
    agent: str = "a",
    removed: tuple[str, ...] = (),
) -> str:
    return _stored(
        "memory_embeddings",
        ns,
        key,
        "active",
        agent,
        label_set_id=label,
        embedding_model=model,
        reach_removed=list(removed),
    )


class _CountedCH(LocalCH):
    """A `LocalCH` that counts each statement on the request's work as the server's client
    does, one row and 100 bytes for each row it answers: `request_work.note_ch_summary`
    counts nothing under private work."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        from server.core import request_work

        rows = await super().query_all(sql, params, **kw)
        request_work.note_ch_summary(
            {"read_rows": len(rows), "read_bytes": 100 * len(rows), "elapsed_ns": 1000}
        )
        return rows


async def _collapse(
    monkeypatch: pytest.MonkeyPatch, *rows: str
) -> tuple[Any, Any, list[tuple[str, str, str, str]], tuple[int, int, int]]:
    """`memory.dedup_collapse` of 'n' over `rows` and the canonical every duplicate names,
    dry and then not, under a label scope that reads `_READ_SET` in the shadow: both
    answers, each restamped document's (namespace, agent, key, model), sorted, and the dry
    pass's counted statements, rows and bytes (`Server-Timing` and the ledger row)."""
    from server.core import label_scope, pg, request_work
    from server.core.label_scope import LabelScope
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_collapse
    from tests.unit.clickhouse_local import ddl_less_vector_codec

    ch = _CountedCH(
        ddl("memory"),
        ddl_less_vector_codec("memory_embeddings"),
        _memory("n", "canon", "active", memory_id=_CANON_ID),
        _document("n", "canon"),
        *rows,
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={_SHADOW: (_READ_SET,)})

    restamped: list[tuple[str, str, str, str]] = []

    async def restamp(rows: list[dict], *, status: str, version: int, ch: Any = None) -> int:
        restamped.extend(
            (r["namespace"], r["agent"], r["memory_key"], r["embedding_model"]) for r in rows
        )
        return len(rows)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.memory.store.dedup._default_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.embeddings._default_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "restamp_embedding_rows", restamp)

    bag = request_work.RequestWork()
    with request_work.bind(bag):
        dry = await handle_memory_dedup_collapse(MemoryDedupCollapseInput(org="o", namespace="n"))
    assert restamped == []
    out = await handle_memory_dedup_collapse(
        MemoryDedupCollapseInput(org="o", namespace="n", dry_run=False)
    )
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return dry, out, sorted(restamped), work


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_collapse_restamps_each_duplicates_mirror_under_the_name_that_stores_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled duplicate is stored in the derived shadow, and a kept version there shares
    the identity and id of the shared row of the target. The pass restamps each duplicate's
    search document under the name that stores the duplicate: the kept duplicate's in the
    shadow, never the active shared row's at the same identity, and both when the shared row
    is a duplicate too. A shadow row the caller cannot read is no pair, so no count or
    restamp names it."""
    dry, out, restamped, _ = await _collapse(
        monkeypatch,
        # The shared row and its kept version, a duplicate the caller reads.
        _memory("n", "k", "active", memory_id=_SHARED_ID),
        _document("n", "k"),
        _memory(_SHADOW, "k", "duplicate", memory_id=_SHARED_ID, label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "k", _READ_SET),
        # A shared row and its kept version, both duplicates the caller reads.
        _memory("n", "both", "duplicate", memory_id=_BOTH_ID, **_DUP),
        _document("n", "both"),
        _memory(_SHADOW, "both", "duplicate", memory_id=_BOTH_ID, label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "both", _READ_SET),
        # A labelled duplicate whose key the target does not hold.
        _memory(_SHADOW, "labelled", "duplicate", label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "labelled", _READ_SET),
        # A duplicate of the target, beside a kept version the caller cannot read.
        _memory("n", "plain", "duplicate", **_DUP),
        _document("n", "plain"),
        _memory(_SHADOW, "plain", "active", label_set_id=_HIDDEN_SET),
        _document(_SHADOW, "plain", _HIDDEN_SET),
        # A duplicate the caller cannot read.
        _memory(_SHADOW, "hidden", "duplicate", label_set_id=_HIDDEN_SET, **_DUP),
        _document(_SHADOW, "hidden", _HIDDEN_SET),
    )
    assert (dry.pairs, dry.canonical_live, dry.orphans, dry.mirror_stale, restamped) == (
        5,
        5,
        0,
        5,
        [
            ("n", "a", "both", "m"),
            ("n", "a", "plain", "m"),
            (_SHADOW, "a", "both", "m"),
            (_SHADOW, "a", "k", "m"),
            (_SHADOW, "a", "labelled", "m"),
        ],
    )
    assert out.restamped == 5


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_collapse_restamps_every_stored_duplicate_and_only_documents_of_the_row_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two keys of one name that hold one id (a namespace restored into itself under another
    agent) are two duplicates, and each one's document is restamped. A key keeps a document
    per embedding model, and a rewrite replaces only its own model's: another model's
    document of an earlier version keeps that version's label set. One under a set the
    caller does not read is neither counted nor restamped; one under the set of the row
    read is."""
    dry, out, restamped, _ = await _collapse(
        monkeypatch,
        _memory("n", "twice", "duplicate", agent="a", memory_id=_TWICE_ID, **_DUP),
        _document("n", "twice", agent="a"),
        _memory("n", "twice", "duplicate", agent="b", memory_id=_TWICE_ID, **_DUP),
        _document("n", "twice", agent="b"),
        # Rewritten under the read set; the old model's document is of the hidden version.
        _memory(_SHADOW, "k", "duplicate", label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "k", _READ_SET),
        _document(_SHADOW, "k", _HIDDEN_SET, model="old"),
        # The old model's document of a version under the read set.
        _memory(_SHADOW, "other", "duplicate", label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "other", _READ_SET),
        _document(_SHADOW, "other", _READ_SET, model="old"),
        # The old model's document of a version that carried a removal its row does not.
        _memory("n", "removed", "duplicate", **_DUP),
        _document("n", "removed"),
        _document("n", "removed", model="old", removed=("n#0:default_label",)),
    )
    assert (dry.pairs, dry.canonical_live, dry.orphans, dry.mirror_stale, restamped) == (
        5,
        5,
        0,
        6,
        [
            ("n", "a", "removed", "m"),
            ("n", "a", "twice", "m"),
            ("n", "b", "twice", "m"),
            (_SHADOW, "a", "k", "m"),
            (_SHADOW, "a", "other", "m"),
            (_SHADOW, "a", "other", "old"),
        ],
    )
    assert out.restamped == 6


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_hidden_document_at_the_key_changes_no_counted_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror reads take every live document at a duplicate's key, those of a version
    the caller does not read included, so they run as private work: the pass's counted
    statements, rows and bytes (`Server-Timing` and the ledger row), and its answer, are the
    same with and without such a document at the key."""
    duplicate = (
        _memory(_SHADOW, "k", "duplicate", label_set_id=_READ_SET, **_DUP),
        _document(_SHADOW, "k", _READ_SET),
    )
    hidden = _document(_SHADOW, "k", _HIDDEN_SET, model="old")
    dry_without, _, restamped_without, work_without = await _collapse(monkeypatch, *duplicate)
    dry_beside, _, restamped_beside, work_beside = await _collapse(monkeypatch, *duplicate, hidden)
    assert work_beside == work_without
    assert dry_beside == dry_without
    assert restamped_beside == restamped_without == [(_SHADOW, "a", "k", "m")]


def test_collapse_is_a_writer_op_hidden_from_mcp() -> None:
    from server.memory.api.ops_graph import memory_dedup_collapse
    from server.operations.base import Role
    from server.operations.toolsets import _MCP_HIDDEN_OPS

    assert memory_dedup_collapse.required_role is Role.WRITER
    assert memory_dedup_collapse.audit is True
    assert "memory.dedup_collapse" in _MCP_HIDDEN_OPS


@pytest.mark.asyncio
async def test_a_canonical_outside_the_read_scope_is_never_seated(
    monkeypatch: pytest.MonkeyPatch, status_read: Callable[[_StatusRead], None]
) -> None:
    """U's duplicate (its embedding still `active`) pointing at V's canonical:
    a search pinned to U drops the duplicate and never shows V's key or text."""
    from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
    from server.memory import store as memory_repo

    only_u = ReadFilters(scope="own_user", user_id="u", session_id=None)
    seen: list[Any] = []

    async def read_status(
        org: str, rows: list[tuple[str, ...]], *, scope: Any = None, ch: Any = None
    ) -> list[DuplicateStatus]:
        seen.append(scope)
        return [_status(row, **_dup("c-v")) for row in rows if row[4] == "k"]

    async def canonical_rows_by_ids(
        org: str, nss: list[str], ids: list[str], *, scope: Any = None, ch: Any = None
    ) -> list[CanonicalRow]:
        seen.append(scope)
        row = dict(_canon("v_key", "v private text"), namespace=nss[0], canonical_id="c-v")
        row["user_id"] = "v"
        if scope is not None and not row_in_read_scope(scope, row["user_id"], row["session_id"]):
            return []
        return [CanonicalRow.from_row(row)]

    status_read(read_status)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonical_rows_by_ids)
    monkeypatch.setattr(sd, "request_scope", lambda: only_u)
    ctx = _ctx([_hit("k", rank=0.9), _hit("b", rank=0.5)])
    await sd.hide_pool_duplicates(ctx)
    assert seen == [only_u, only_u]
    assert [h.memory_key for h in ctx.all_hits] == ["b"]
    dumped = json.dumps([h.model_dump() for h in ctx.all_hits], default=str)
    assert "v_key" not in dumped and "v private text" not in dumped


@pytest.mark.asyncio
async def test_repo_duplicate_reads_carry_the_read_scope() -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.memory import store as memory_repo

    sqls: list[tuple[str, dict]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict]:
            sqls.append((sql, params or {}))
            return []

    one_session = ReadFilters(scope="own_session", user_id="u", session_id="s")
    cid = "11111111-1111-1111-1111-111111111111"
    await memory_repo.status_by_rows(
        "o", [RowKey("n", "a", "u", "s", "k")], scope=one_session, ch=_CH()
    )
    await memory_repo.canonical_rows_by_ids("o", ["n"], [cid], scope=one_session, ch=_CH())
    for sql, params in sqls:
        assert "user_id = {scope_uid:String}" in sql and "session_id = {scope_sid:String}" in sql
        assert params["scope_uid"] == "u" and params["scope_sid"] == "s"


# ---------------------------------------------------------------- repo statements


@pytest.mark.asyncio
async def test_repo_readers_never_alias_an_aggregate_to_its_source_column() -> None:
    from server.memory import store as memory_repo

    sqls: list[tuple[str, dict]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict]:
            sqls.append((sql, params or {}))
            return []

    ch = _CH()
    whole = WHOLE_NAMESPACE
    rows = [RowKey("n", "a", "-", "-", k) for k in ("k2", "k1", "k1")]
    await memory_repo.status_by_rows(
        "o", [*rows, RowKey("n", "a", "-", "-", "")], scope=whole, ch=ch
    )
    await memory_repo.canonical_rows_by_ids(
        "o", ["n"], ["not-a-uuid", "11111111-1111-1111-1111-111111111111"], scope=whole, ch=ch
    )
    assert await memory_repo.canonical_rows_by_ids("o", ["n"], ["junk"], scope=whole, ch=ch) == []
    await memory_repo.find_duplicate_pairs("o", "n", key_prefix="lesson_", ch=ch)
    await memory_repo.embedding_mirror_for_keys("o", "n", ["k"], ch=ch)
    assert len(sqls) == 4
    assert sqls[0][1]["rows"] == sorted(set(rows)) and "AS canonical_id" in sqls[0][0]
    assert (
        sqls[1][1]["ids"] == ["11111111-1111-1111-1111-111111111111"]
        and "status = 'active'" in sqls[1][0]
    )
    assert "startsWith(memory_key, {prefix:String})" in sqls[2][0]
    for sql, _ in sqls:
        assert "AS status" not in sql and "AS version" not in sql
    # the two search-path reads never pay the read-your-writes Keeper round-trip
    assert all("select_sequential_consistency = 0" in sqls[i][0] for i in (0, 1))
    assert await memory_repo.restamp_embedding_rows([], status="duplicate", version=1, ch=ch) == 0


@pytest.mark.parametrize(
    "dup_row, live_row",
    [
        (("a", "u", "s1"), ("a", "u", "s2")),  # two sessions of one user
        (("a", "u1", "-"), ("a", "u2", "-")),  # two users, no session
    ],
)
@pytest.mark.asyncio
async def test_a_duplicate_is_hidden_though_another_writer_holds_its_key_active(
    truth: SimpleNamespace,
    status_read: Callable[[_StatusRead], None],
    dup_row: tuple[str, str, str],
    live_row: tuple[str, str, str],
) -> None:
    async def read_status(
        org: str, rows: list[tuple[str, ...]], *, scope: Any = None, ch: Any = None
    ) -> list[DuplicateStatus]:
        return [
            _status(("ns", *dup_row, "k"), **_dup("c-1")),
            _status(("ns", *live_row, "k"), **_ACTIVE),
        ]

    status_read(read_status)
    truth.canon = {"c-1": _canon("canon_a")}
    ctx = _ctx([_hit("k", rank=0.9, who=dup_row), _hit("k", rank=0.8, who=live_row)])
    await sd.hide_pool_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["canon_a", "k"]
    assert ctx.all_hits[1]._row_identity == live_row
