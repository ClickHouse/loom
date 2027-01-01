"""The reads of `memory.search` beside its fact and chunk legs, under `own` rows
(`per_item_scope.Rows`): each renders the label condition on the table it reads, so it
keeps the caller's own rows of a set that carries items, and no other writer's. The anchor
pool, key match and the digest descent rank search documents by the memory row each is of
(`label_scope.OWN_ACTOR_KEYS`), as the fact leg does; the reads of the found rows' tags and
of the entities the mention boost weighs take the same term on the embeddings, and the read
of their usage counters the writer column of `loom.memory`. A hit of the caller's own row
is labelled by the shadow it is stored in, and carries the tags and usage of its row there,
and under the Postgres authority the heads a hit is checked against keep the caller's own
by writer, and the private fold reads its heads in the shadow too. Under either authority
the reads of a hit's duplicate status, its canonical and its successor keep the caller's
own rows by writer, so the caller's own duplicate is replaced by its own canonical. The
read of a chunk's parent classes that `memory.get` and `memory.ask` run after their chunk
reads takes the embeddings' term too."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.api.models_search import MemorySearchInput
from server.memory.domain.search_sql import EMBEDDINGS

ORG, NS, SHADOW = "acme", "eng", "eng~derived"
ME, OTHER = "sa:x", "sa:w"
# A set of entries alone, and one that carries items.
PLAIN, ITEMS = 11, 12
# The caller reads set 11 and set 12, whose items its per-item check admits.
SCOPE = LabelScope(
    targets=(NS,),
    org=ORG,
    shadows={SHADOW: (PLAIN, ITEMS)},
    per_item={SHADOW: frozenset({ITEMS})},
    own_actor=ME,
)
# What an earlier release's client's `memory.search` serves (`client_build`).
EARLIER = PerItemScope(Items.ADMITTED, Rows.OWN, own_actor=ME)
# The writer term of a read of `loom.memory`: the caller's rows of the set that carries items.
WRITER_TERM = "(label_set_id IN {ls_l0_k:Array(UInt64)} AND actor = {ls_o:String})"
# The id of a canonical, and of a successor, a hit names.
NAMED_ID = "00000000-0000-0000-0000-0000000000c1"


@pytest.fixture
def earlier() -> Iterator[None]:
    """A read under what an earlier release's client's search serves."""
    with per_item_scope.bound(EARLIER):
        yield


@pytest.fixture
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """`label_scope.scope` answers `SCOPE` for the namespace."""

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert set(targets) == {NS}
        return SCOPE

    monkeypatch.setattr(label_scope, "scope", scope_of)


def _document_term(alias: str) -> str:
    """The shared condition on the embeddings, which keeps a document whose memory row of
    the set that carries items the caller wrote."""
    term = label_scope.namespaces_sql(SCOPE, {}, alias=alias, table=EMBEDDINGS)
    assert "FROM loom.memory FINAL" in term and "actor = {ls_o:String}" in term
    return term


def _own_bound(params: dict[str, Any]) -> tuple[Any, ...]:
    return params["ls_l0"], params["ls_l0_k"], params["ls_o"], params["ls_oo"]


def _input(**kw: Any) -> MemorySearchInput:
    return MemorySearchInput(org=ORG, namespace=NS, query="list price", **kw)


def _anchor_pool() -> tuple[str, dict[str, Any]]:
    from server.memory.app.search.sql import _anchor_pool_where

    params: dict[str, Any] = {}
    return " AND ".join(_anchor_pool_where(_input(), params, SCOPE)), params


def _key_match() -> tuple[str, dict[str, Any]]:
    from server.memory.app.search.sql import _key_match_where

    params: dict[str, Any] = {}
    return " AND ".join(_key_match_where(_input(), params, SCOPE)), params


def _digest_descent() -> tuple[str, dict[str, Any]]:
    from server.memory.app.search.sql import _digest_descent_where

    params: dict[str, Any] = {}
    return " AND ".join(_digest_descent_where(_input(), params, SCOPE)), params


@pytest.mark.parametrize(
    ("render", "alias"),
    [
        pytest.param(_anchor_pool, "e", id="anchor pool"),
        pytest.param(_key_match, "e", id="key match"),
        pytest.param(_digest_descent, "", id="digest descent"),
    ],
)
def test_each_ranked_arm_reads_the_readers_own_rows(earlier: None, render: Any, alias: str) -> None:
    """Fails when an arm that ranks search documents beside the fact leg reads none of the
    caller's own rows of a set that carries items under `own`, or reads another writer's."""
    sql, params = render()
    assert _document_term(alias) in sql
    assert _own_bound(params) == ([PLAIN], [ITEMS], ME, ORG)


async def test_the_side_reads_of_a_search_read_the_readers_own_rows(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the found rows' tags, the entities the mention boost weighs
    or the rows' usage counters leaves out the caller's own rows of a set that carries
    items: a tag filter would drop the row a leg found, and its boost and usage would be
    lost."""
    from server.memory.app.search import payload, ranking
    from server.memory.app.search_tag_filter import read_row_tags

    statements: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            statements.append((sql, params))
            return []

    monkeypatch.setattr("server.memory.app.search_tag_filter.get_client", lambda: _CH())
    monkeypatch.setattr(ranking, "get_client", lambda: _CH())
    await read_row_tags(ORG, [NS], ["k"])
    hit = SimpleNamespace(memory_key="k", entities=None)
    ctx = SimpleNamespace(
        input=_input(mention_boost=0.5), all_hits=[hit], namespaces=[NS], actual_work={}
    )
    await ranking._apply_mention_boost(ctx)  # type: ignore[arg-type]
    await payload._usage_rows(
        _CH(),  # type: ignore[arg-type]
        ORG,
        [NS],
        ["k"],
        user_id=None,
        session_id=None,
        session_ids=[],
        agent=None,
        run_id=None,
    )
    tags, entities, usage = statements
    for sql, params in (tags, entities):
        assert "FROM loom.memory_embeddings FINAL" in sql and _document_term("") in sql
        assert _own_bound(params) == ([PLAIN], [ITEMS], ME, ORG)
    sql, params = usage
    assert "FROM loom.memory FINAL" in sql and WRITER_TERM in sql
    assert (params["ls_l0_k"], params["ls_o"]) == ([ITEMS], ME)


async def test_a_chunks_parent_classes_read_the_readers_own_rows(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of a chunk's parent classes that `memory.get` and `memory.ask`
    run after their chunk reads leaves out the caller's own rows of a set that carries
    items: the chunk of such a row would name no class."""
    from server.memory.store import lookups

    statements: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            statements.append((sql, params))
            return []

    monkeypatch.setattr(lookups.probation, "held_out", lambda: False)
    chunk = {"parent_memory_key": "k"}
    await lookups.with_parent_classes(
        [chunk],
        org=ORG,
        namespace=NS,
        session_id=None,
        session_ids=[],
        run_id=None,
        ch=_CH(),  # type: ignore[arg-type]
        agent="*",
        user_id=None,
    )
    [(sql, params)] = statements
    assert "FROM loom.memory_embeddings FINAL" in sql and _document_term("") in sql
    assert _own_bound(params) == ([PLAIN], [ITEMS], ME, ORG)


class _StoredCH:
    """Answers the usage, ledger and tag reads with the caller's own row stored in the
    shadow: its usage row, tags and ledger credits (an outcome label and a write's
    evidence) under the shadow, and beside them a label an earlier build recorded under
    the target's name, which no target row of the id holds here."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        self.calls.append((sql, params))
        if "loom.memory_usage_events" in sql:
            credit = dict.fromkeys(
                ("used_count", "used_cited_count", "harm_count", "evidence_count", "acted_count"),
                0,
            )
            return [
                {**credit, "namespace": SHADOW, "mid": "m1", "used_count": 2},
                {**credit, "namespace": SHADOW, "mid": "m1", "evidence_count": 1},
                {**credit, "namespace": NS, "mid": "m1", "used_count": 5, "harm_count": 1},
            ]
        if "AS mids" in sql:
            row = {"mids": ["m1"], "pinned": 1, "evidence_count": 1, "reinforcement_base": 1}
            return [{"namespace": SHADOW, "memory_key": "k", **row}]
        if "FROM loom.memory_embeddings FINAL" in sql:
            writer = {"agent": "a", "user_id": "u1", "session_id": "s1"}
            return [{"namespace": SHADOW, "memory_key": "k", **writer, "tags": ["decision"]}]
        return []


def _stored_hit() -> Any:
    """A wire hit of the caller's own row stored in the shadow, as a parked page restores
    it: it names the target, and its row's namespace and writer ride privately."""
    from server.memory.api.models_search import _MemorySearchHit

    hit = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        namespace=NS,
    )
    hit._row_namespace = SHADOW  # type: ignore[attr-defined]
    hit._row_identity = ("a", "u1", "s1")  # type: ignore[attr-defined]
    return hit


async def test_a_hit_of_the_readers_own_row_carries_its_usage_and_tags(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit whose row is stored in the shadow is matched to the rows the usage
    and tag reads return by the namespace it names, the target: those rows are keyed by the
    shadow, so the hit would read zero counters, unpinned and no tags, and a hard tag
    filter would drop it; or when the row's ledger credits are not read under the shadow it
    is stored in, or a credit under the target's name counts for it: such a credit is the
    target row's of its id, and here no target row holds it, so it counts for no row."""
    from server.memory.app.search import payload
    from server.memory.app.search_tag_filter import enforce_hard_tag_filter

    ch = _StoredCH()
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.search_tag_filter.get_client", lambda: ch)
    hit = _stored_hit()
    assert await payload._fill_hit_usage([hit], _input(include_usage=True), [NS]) == 1
    assert (hit.used_count, hit.harm_count, hit.evidence_count, hit.pinned) == (2, 0, 2, True)
    [ledger] = [params for sql, params in ch.calls if "loom.memory_usage_events" in sql]
    assert ledger["nss"] == [SHADOW]
    assert await payload._fill_hit_tags([hit], _input(include_tags=True), [NS]) == 1
    assert hit.tags == ["decision"]
    work: dict[str, Any] = {}
    kept = await enforce_hard_tag_filter([_stored_hit()], _input(tags=["decision"]), work, [NS])
    assert len(kept) == 1 and work["tag_filter_dropped"] == 0


@pytest.mark.parametrize(
    ("rows", "home"), [(Rows.OWN, SHADOW), (Rows.NONE, NS)], ids=["own", "none"]
)
async def test_a_hit_is_labelled_by_the_shadow_its_own_row_is_read_in(
    monkeypatch: pytest.MonkeyPatch, rows: Rows, home: str
) -> None:
    """Fails when a hit served from a shadow whose only readable set is read on the
    caller's own rows alone is labelled by the namespace, whose audience is wider than the
    shadow's; or when a read that serves no row of the shadow is labelled by it."""
    from server.memory.app.search import hit_labels

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        return replace(SCOPE, shadows={SHADOW: (ITEMS,)})

    monkeypatch.setattr(label_scope, "scope", scope_of)
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, rows, own_actor=ME)):
        assert await hit_labels._homes(ORG, {NS}) == {NS: home}


def _pg_reads() -> list[Any]:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.search_types import RowKey
    from server.memory.store import pg_memory

    row = RowKey(SHADOW, "a", "u1", "s1", "k")
    # a read of every user and session
    every: dict[str, Any] = {"user_id": None, "session_id": None, "session_ids": []}
    return [
        pytest.param(
            lambda: pg_memory.superseded_heads(ORG, [row], scope=WHOLE_NAMESPACE),
            id="superseded_heads",
        ),
        pytest.param(
            lambda: pg_memory.chunk_heads(ORG, [(SHADOW, "a", "u1", "k")]), id="chunk_heads"
        ),
        pytest.param(
            lambda: pg_memory.parent_heads(ORG, NS, [row], ["k"], agent=None, run_id=None, **every),
            id="parent_heads",
        ),
        pytest.param(
            lambda: pg_memory.usage_rows(ORG, [NS], ["k"], agent=None, run_id=None, **every),
            id="usage_rows",
        ),
        pytest.param(
            lambda: pg_memory.live_versions(ORG, [(SHADOW, "a", "u1", "s1", "k", "", 1, "")]),
            id="live_versions",
        ),
        pytest.param(
            lambda: pg_memory.duplicate_status(ORG, [row], scope=WHOLE_NAMESPACE),
            id="duplicate_status",
        ),
        pytest.param(
            lambda: pg_memory.active_heads_by_ids(ORG, [NS], [NAMED_ID], scope=WHOLE_NAMESPACE),
            id="active_heads_by_ids",
        ),
        pytest.param(
            lambda: pg_memory.successor_heads(ORG, [NS], [NAMED_ID], scope=WHOLE_NAMESPACE),
            id="successor_heads",
        ),
    ]


@pytest.mark.parametrize("read", _pg_reads())
async def test_the_postgres_heads_a_hit_is_checked_against_keep_the_readers_own(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    """Fails when a head read the Postgres authority checks a search hit, or the canonical
    or successor it names, against renders `own` without the writer: the caller's own heads
    of a set that carries items would read as gone, and their hits would be dropped, or
    their canonical or successor unnamed."""
    from server.core import pg

    statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        statements.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await read()
    sql, args = statements[0]
    term = re.search(
        r"\((?:c\.)?namespace = (\$\d+)::text AND \((?:c\.)?row->>'label_set_id'\)::numeric"
        r" = ANY\((\$\d+)::numeric\[\]\) AND (?:c\.)?row->>'actor' = (\$\d+)::text\)",
        sql,
    )
    assert term is not None, sql
    shadow, sets, actor = (args[int(n[1:]) - 1] for n in term.groups())
    assert (shadow, sets, actor) == (SHADOW, [ITEMS], ME)


def _dedup_reads() -> list[Any]:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.search_types import RowKey
    from server.memory.store import dedup

    row = RowKey(SHADOW, "a", "u1", "s1", "k")
    ids = [NAMED_ID]
    return [
        pytest.param(
            lambda ch: dedup.status_by_rows(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch),
            id="status_by_rows",
        ),
        pytest.param(
            lambda ch: dedup.canonical_rows_by_ids(ORG, [NS], ids, scope=WHOLE_NAMESPACE, ch=ch),
            id="canonical_rows_by_ids",
        ),
        pytest.param(
            lambda ch: dedup.superseded_successors(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch),
            id="superseded_successors",
        ),
        pytest.param(
            lambda ch: dedup.read_ids_in_scope(ORG, [NS], ids, scope=WHOLE_NAMESPACE, ch=ch),
            id="read_ids_in_scope",
        ),
    ]


@pytest.mark.parametrize("read", _dedup_reads())
async def test_the_duplicate_and_successor_reads_keep_the_readers_own(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    """Fails when a ClickHouse read the duplicate or successor step of a search judges a
    hit by renders `own` without the writer: the caller's own duplicate would be served
    beside its canonical, its own canonical dropped, or its successor unnamed."""
    from server.core import pg

    statements: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            statements.append((sql, params))
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    await read(_CH())
    [(sql, params)] = statements
    assert "FROM loom.memory FINAL" in sql and WRITER_TERM in sql
    assert (params["ls_l0_k"], params["ls_o"]) == ([ITEMS], ME)


def _own_duplicate_hit() -> Any:
    """A wire hit of the caller's own row stored in the shadow, which the write-time dedup
    marked a duplicate of another of the caller's rows of its set."""
    from server.memory.api.models_search import _MemorySearchHit

    hit = _MemorySearchHit(
        memory_key="dup",
        memory_type="semantic",
        content_excerpt="a copy",
        distance=0.1,
        similarity=0.9,
        rank_score=0.9,
        status="active",
        namespace=NS,
    )
    hit._row_namespace = SHADOW  # type: ignore[attr-defined]
    hit._row_identity = ("a", "u1", "s1")  # type: ignore[attr-defined]
    return hit


def _own_row(key: str, **cols: Any) -> dict[str, Any]:
    """The caller's own row of the set that carries items, stored in the shadow."""
    from tests.unit.memory_rows import projection_row

    return projection_row(
        org=ORG, namespace=SHADOW, agent="a", user_id="u1", session_id="s1", memory_key=key, **cols
    )


_CANONICAL = {
    "memory_id": NAMED_ID,
    "memory_type": "semantic",
    "value": "the canonical text",
    "version": 3,
    "source_class": "asserted",
    "label_set_id": ITEMS,
    "actor": ME,
}


def _ch_answers(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """ClickHouse's answer to the duplicate step's reads: the caller's own rows, when the
    statement keeps them by their writer."""
    if WRITER_TERM not in sql or params.get("ls_o") != ME:
        return []
    if "AS row_status" in sql:
        return [{**_own_row("dup"), "row_status": "duplicate", "canonical_id": NAMED_ID}]
    return [{**_own_row("canon", **_CANONICAL), "canonical_id": NAMED_ID}]


def _pg_answers(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
    """The Postgres authority's answer to the duplicate step's reads of the heads: the
    caller's own heads, when the statement keeps them by their writer."""
    from server.memory.domain.head_row import TYPED_HEAD_FIELDS
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import CONTENT_KEY, sealed

    writer = re.search(r"row->>'actor' = \$(\d+)::text", sql)
    if writer is None or args[int(writer[1]) - 1] != ME:
        return []
    if "AS row_status" in sql:
        return [{**_own_row("dup"), "row_status": "duplicate", "canonical_id": NAMED_ID}]
    row = _own_row("canon", **_CANONICAL)
    typed = {col: row[col] for col in TYPED_HEAD_FIELDS}
    return [{**typed, "row": sealed(pg_memory.encode_row(row)), "content_key": CONTENT_KEY}]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_readers_own_duplicate_is_replaced_by_its_own_canonical(
    earlier: None, scoped: None, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when the duplicate step leaves out the caller's own duplicate of a set that
    carries items, so it is served beside its canonical; leaves out its own canonical, so
    the duplicate is dropped with no substitute; or matches the canonical, stored in the
    shadow, by that name, while the hit names the target."""
    from server.core import pg
    from server.memory.app import served_duplicates
    from server.memory.store import dedup

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            return _ch_answers(sql, params)

    async def fetch(sql: str, *args: Any) -> list[Any]:
        return _pg_answers(sql, args)

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(dedup, "_default_client", lambda: _CH())
    monkeypatch.setattr(pg, "fetch", fetch)
    ctx = SimpleNamespace(input=_input(), all_hits=[_own_duplicate_hit()], actual_work={})
    await served_duplicates.hide_pool_duplicates(ctx)
    [seated] = ctx.all_hits
    assert (seated.memory_key, seated.resolved_from) == ("canon", "dup")
    assert ctx.actual_work == {"duplicates_hidden": 1, "duplicates_resolved": 1}


async def test_a_set_chunks_postgres_row_is_the_readers_own(
    earlier: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the private fold, under the Postgres authority, reads no head in the
    shadow a served row is stored in, so none of the caller's own set chunks of a set that
    carries items folds; keys a shadow head by another namespace than its row's, where the
    fold looks it up by the row's; or keeps another writer's head of the set."""
    from server.core import pg
    from server.memory.app.retrieval import pool
    from server.memory.domain.search_types import RowKey
    from server.memory.store import pg_memory

    def head(key: str, actor: str) -> dict[str, Any]:
        return {
            "namespace": SHADOW,
            "agent": "a",
            "user_id": "u1",
            "session_id": "s1",
            "memory_key": key,
            "memory_type": "semantic",
            "value": f"{key} of {actor}",
            "label_set_id": ITEMS,
            "reach_removed": [],
            "actor": actor,
        }

    stored = {
        (ORG, SHADOW, "a", "u1", "s1", k): head(k, a) for k, a in (("mine", ME), ("theirs", OTHER))
    }

    async def heads_by_keys(keys: Any) -> dict[tuple[str, ...], dict[str, Any]]:
        # the heads of the exact keys asked for, as the statement joins them
        return {k: stored[k] for k in keys if k in stored}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    q = SimpleNamespace(scope="private", org=ORG, namespace=NS, label=SCOPE)
    # The served rows of the embeddings name the shadow they are stored in.
    rows = [
        {"namespace": SHADOW, "agent": "a", "user_id": "u1", "session_id": "s1", "memory_key": k}
        for k in ("mine", "theirs")
    ]
    values = await pool._row_values(None, q, rows)  # type: ignore[arg-type]
    assert values == {RowKey(SHADOW, "a", "u1", "s1", "mine"): (f"mine of {ME}", "semantic")}
