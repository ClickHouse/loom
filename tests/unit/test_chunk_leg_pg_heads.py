"""Under Postgres, memory.search reads no `loom.memory FINAL`: the chunk leg judges,
dates and classes its chunks' parents by their heads, `include_usage` reads the heads'
counters and the set-chunk values the heads' values. On ClickHouse every statement stays
as it was.

The chunk leg's lists match in both modes: `test_both_modes_serve_the_same_chunks` runs
each mode's statements on clickhouse-local over one fixture, the Postgres heads faked
from the same rows (the head reads themselves are checked against a real Postgres in
`tests/integration/test_search_heads_pg.py`)."""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import naming, pg
from server.core.label_scope import LabelScope
from server.memory.domain.search_types import RowKey
from server.memory.store import pg_memory
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl
from tests.unit.test_memory_search_service import StubCH, _q


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)


class _Stored(NamedTuple):
    status: str
    deleted: bool
    anchor: datetime | None
    valid: datetime | None
    source_class: str = "asserted"
    attested: bool = False


class _Heads:
    """`pg_memory.parent_heads` over a fixed set of heads, each keyed by (namespace, agent,
    user_id, session_id, memory_key), recording the keys read: each exact key's head, and
    each key's newest dates, its classes and whether one is an `external` head that does
    not attest its content, over its live heads inside the read's bounds. A head the
    reader's labels hide is stored deleted, as the read answers it. No head stores a run,
    so a read bounded to one dates and classes no key."""

    def __init__(self, heads: dict[tuple[str, str, str, str, str], _Stored]) -> None:
        self.heads = heads
        self.reads: list[list[tuple[str, ...]]] = []
        self.dated: list[list[str]] = []

    async def __call__(
        self,
        org: str,
        namespace: str,
        keys: Any,
        memory_keys: Any,
        *,
        agent: str | None,
        user_id: str | None,
        session_id: str | None,
        session_ids: Any,
        run_id: str | None,
    ) -> Any:
        self.reads.append(sorted(tuple(k) for k in keys))
        self.dated.append(sorted(memory_keys))
        found = {
            k: pg_memory.ParentHead(h.status, h.deleted)
            for k in keys
            if (h := self.heads.get(tuple(k))) is not None
        }

        def reached(k: tuple[str, str, str, str, str]) -> bool:
            return (
                run_id is None
                and agent in (None, k[1])
                and user_id in (None, k[2])
                and session_id in (None, k[3])
                and (not session_ids or k[3] in session_ids)
            )

        dates = {}
        for key in memory_keys:
            live = [
                h for k, h in self.heads.items() if k[-1] == key and not h.deleted and reached(k)
            ]
            if live:
                dates[key] = pg_memory.KeyHeads(
                    max((h.anchor for h in live if h.anchor), default=None),
                    max((h.valid for h in live if h.valid), default=None),
                    tuple(sorted({h.source_class for h in live})),
                    any(not h.attested for h in live if h.source_class == "external"),
                )
        return pg_memory.ParentRead(found, dates)


def _head(
    status: str = "active",
    *,
    deleted: bool = False,
    anchor: datetime | None = None,
    valid: datetime | None = None,
    source_class: str = "asserted",
    attested: bool = False,
) -> _Stored:
    return _Stored(status, deleted, anchor, valid, source_class, attested)


def _cand(
    session: str, index: int, parent: str, distance: float, user: str = "u", namespace: str = "ns"
) -> Any:
    return {
        "namespace": namespace,
        "agent": "bot",
        "user_id": user,
        "session_id": session,
        "chunk_index": index,
        "parent_memory_key": parent,
        "distance": distance,
    }


def _row(session: str, index: int, parent: str, distance: float, **extra: Any) -> Any:
    return {
        **_cand(session, index, parent, distance),
        "memory_key": f"chunk:{session}:{index}",
        "memory_type": "episodic",
        "content_excerpt": "harbor binoculars",
        "content_full": "harbor binoculars",
        "content_sha256": "x",
        "entity_overlap_count": 0,
        "is_neighbor": 0,
        "session_date": "1970-01-01 00:00:00",
        **extra,
    }


async def _leg(ch: Any, **q: Any) -> Any:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    query = _q(entity_filter=[], query_text="harbor binoculars", **q)
    return await _search_memory_chunks(ch, query, {"q": query.query_vec})


# ---------------------------------------------------------------- the statements


@pytest.mark.asyncio
async def test_postgres_chunk_statements_read_no_memory_and_no_parent_dates(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_memory, "parent_heads", _Heads({}))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5)

    (sql1, p1), (sql2, _p2) = ch.query_all_calls
    for sql in (sql1, sql2):
        assert "loom.memory FINAL" not in sql
        assert "loom.memory_embeddings" not in sql  # no parent dates, and no hard tags
    assert "c.agent AS agent" in sql1 and "c.user_id AS user_id" in sql1
    assert "pd_memory_key" not in sql2
    assert "AS session_date" in sql2 and "ss.ss_session_id = c.session_id" in sql2
    assert p1["chunk_limit"] == 30


@pytest.mark.asyncio
async def test_clickhouse_chunk_statements_keep_the_parent_filter_and_its_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "parent_heads", no_postgres, raising=False)
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5)

    (sql1, _p1), (sql2, _p2) = ch.query_all_calls
    for sql in (sql1, sql2):
        # the parent in the namespace the chunk is stored in
        assert "AND (c.namespace, c.agent, if(c.user_id = '', '-', c.user_id)" in sql
        assert "NOT IN (SELECT namespace, agent, if(user_id = '', '-', user_id)" in sql
        assert "FROM loom.memory FINAL" in sql
    assert "c.namespace AS namespace" in sql1
    assert "c.agent AS agent" in sql1 and "c.user_id AS user_id" in sql1
    assert ") AS pd ON pd.pd_memory_key = c.parent_memory_key" in sql2
    assert "toString(coalesce(ss.session_date, pd.temporal_anchor, toDateTime(0)))" in sql2


@pytest.mark.asyncio
async def test_hard_tags_still_need_a_tagged_parent_under_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_memory, "parent_heads", _Heads({}))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5, tags=["workflow:w"])

    for sql, params in ch.query_all_calls:
        assert "c.parent_memory_key IN (SELECT memory_key FROM loom.memory_embeddings FINAL" in sql
        assert "loom.memory FINAL" not in sql
        assert params["tags"] == ["workflow:w"]


# ---------------------------------------------------------------- the head reads


@pytest.mark.asyncio
async def test_an_unserved_parent_drops_its_chunks_and_a_headless_parent_stays(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("ns", "bot", "u", "s1", "gone"): _head("superseded"),
            ("ns", "bot", "u", "s2", "deleted"): _head(deleted=True),
            ("ns", "bot", "u", "s3", "live"): _head(),
            # an anonymous user stored blank: the chunk's '-' matches it
            ("ns", "bot", "", "s5", "rejected"): _head("rejected"),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [
            _cand("s1", 0, "gone", 0.1),
            _cand("s2", 0, "deleted", 0.2),
            _cand("s3", 0, "live", 0.3),
            _cand("s4", 0, "orphan", 0.4),
            _cand("s5", 0, "rejected", 0.5, user="-"),
        ],
        [],
    ]
    await _leg(ch, top_k=5)

    assert len(heads.reads) == 1  # one read for every candidate's parent
    assert ("ns", "bot", "", "s5", "rejected") in heads.reads[0]
    assert ("ns", "bot", "-", "s5", "rejected") in heads.reads[0]
    _sql2, p2 = ch.query_all_calls[1]
    assert p2["cand_sess"] == ["s3", "s4"]


@pytest.mark.asyncio
async def test_stage_one_runs_again_at_double_its_limit_reading_new_parents_only(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # top_k 1: stage 2's LIMIT is 3 and stage 1's 6
    gone = [_cand(f"g{i}", 0, f"gone{i}", 0.01 * i) for i in range(4)]
    live = [_cand(f"l{i}", 0, f"live{i}", 0.1 + 0.01 * i) for i in range(6)]
    heads = _Heads({("ns", "bot", "u", f"g{i}", f"gone{i}"): _head("superseded") for i in range(4)})
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [(gone + live)[:6], gone + live, []]
    await _leg(ch, top_k=1)

    (_s1, first), (_s2, second), (_s3, stage2) = ch.query_all_calls
    assert (first["chunk_limit"], second["chunk_limit"]) == (6, 12)
    assert [p for *_, p in heads.reads[1]] == ["live2", "live3", "live4", "live5"]
    assert heads.dated[1] == ["live2", "live3", "live4", "live5"]
    # the rerun's first six served candidates, as ClickHouse's own filter keeps them
    assert stage2["cand_sess"] == [f"l{i}" for i in range(6)]


@pytest.mark.asyncio
async def test_stage_one_stops_running_again_at_eight_times_its_limit(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # every chunk of the scope is under a retired parent; top_k 1: stage 1's LIMIT is 6
    gone = [_cand(f"g{i}", 0, f"gone{i}", 0.001 * i) for i in range(100)]
    heads = _Heads(
        {("ns", "bot", "u", f"g{i}", f"gone{i}"): _head("superseded") for i in range(100)}
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [gone[:6], gone[:12], gone[:24], gone[:48], gone[:96]]
    assert await _leg(ch, top_k=1) == []

    assert [p["chunk_limit"] for _sql, p in ch.query_all_calls] == [6, 12, 24, 48]
    assert sum(len(read) for read in heads.reads) == 48  # each parent read once


@pytest.mark.asyncio
async def test_a_short_stage_one_does_not_run_again(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads({("ns", "bot", "u", "g", "gone"): _head("superseded")})
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [[_cand("g", 0, "gone", 0.1), _cand("l", 0, "live", 0.2)], []]
    await _leg(ch, top_k=1)

    assert len(ch.query_all_calls) == 2
    assert ch.query_all_calls[1][1]["cand_sess"] == ["l"]


@pytest.mark.asyncio
async def test_window_rows_are_judged_in_one_read_after_the_windows(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("ns", "bot", "u", "s1", "live"): _head(anchor=datetime(2025, 1, 2, 3, 4, 5)),
            ("ns", "bot", "u", "s1", "gone"): _head("superseded"),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [_cand("s1", 0, "live", 0.1)],
        [
            _row("s1", 0, "live", 0.1),
            _row("s1", 1, "gone", 0.15, is_neighbor=1),
            _row("s2", 0, "orphan", 0.2, is_neighbor=1),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    assert [r for read in heads.reads for r in read] == [
        ("ns", "bot", "u", "s1", "live"),
        ("ns", "bot", "u", "s1", "gone"),
    ]
    assert len(heads.reads) == 2
    assert [h.memory_key for h in hits] == ["chunk:s1:0"]
    assert (hits[0].temporal_anchor, hits[0].valid_at) == ("2025-01-02 03:04:05", "")


@pytest.mark.asyncio
async def test_a_chunk_is_dated_by_its_session_digest_else_its_parent_key(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("ns", "bot", "u", "s1", "p"): _head(anchor=datetime(2025, 1, 2, 3, 4, 5)),
            # another session's copy of the key is newer, a deleted one newer still
            ("ns", "bot", "u", "s3", "p"): _head(
                "superseded", anchor=datetime(2025, 2, 1), valid=datetime(2025, 2, 2)
            ),
            ("ns", "bot", "u", "s4", "p"): _head(deleted=True, anchor=datetime(2026, 1, 1)),
            # the memory.set row whose value was cut into the chunks of memory.set:k
            ("ns", "bot", "u", "s1", "k"): _head(
                anchor=datetime(2025, 3, 1), valid=datetime(2025, 3, 2)
            ),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [_cand("s1", 0, "p", 0.1), _cand("s2", 0, "p", 0.2), _cand("memory.set:k", 0, "k", 0.3)],
        [
            _row("s1", 0, "p", 0.1),
            _row("s2", 0, "p", 0.2, session_date="2024-06-01 00:00:00"),
            _row("memory.set:k", 0, "k", 0.3),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    dates = {h.memory_key: (h.temporal_anchor, h.valid_at) for h in hits}
    assert dates == {
        "chunk:s1:0": ("2025-02-01 00:00:00", "2025-02-02 00:00:00"),
        "chunk:s2:0": ("2024-06-01 00:00:00", "2024-06-01 00:00:00"),
        "chunk:memory.set:k:0": ("2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    }
    assert heads.dated == [["k", "p"]]  # each key's dates are read once


@pytest.mark.asyncio
async def test_a_chunk_names_the_copied_class_of_its_parent_key_s_live_heads(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk is served under the strictest class of its parent key's live heads, under
    any identity and whatever dates it, `""` when every one was written in Loom; a deleted
    head counts for none, and a chunk whose parent has no live head is `imported`. It
    repeats an unattested `external` row when one of its live `external` heads does not
    attest its content, whatever class it names: an unattested head of another class does
    not count, and an imported head beside such an external one does not hide it."""
    heads = _Heads(
        {
            # an attested external head beside an unattested head of Loom's own
            ("ns", "bot", "u", "s1", "p"): _head(),
            ("ns", "bot", "u", "s3", "p"): _head(
                "superseded", source_class="external", attested=True
            ),
            ("ns", "bot", "u", "s4", "p"): _head(deleted=True, source_class="external"),
            # an unattested external head beside an attested imported one
            ("ns", "bot", "u", "s1", "k"): _head(source_class="imported", attested=True),
            ("ns", "bot", "u", "s2", "k"): _head(source_class="external"),
            ("ns", "bot", "u", "s1", "own"): _head(source_class="extracted"),
            ("ns", "bot", "u", "s5", "gone"): _head(deleted=True),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    cands = [
        _cand("s1", 0, "p", 0.1),
        _cand("s2", 0, "p", 0.2),
        _cand("memory.set:k", 0, "k", 0.3),
        _cand("s1", 1, "own", 0.4),
        _cand("s6", 0, "gone", 0.5),
        _cand("s7", 0, "", 0.6),
    ]
    ch.query_all_returns += [
        cands,
        [
            _row("s1", 0, "p", 0.1),
            _row("s2", 0, "p", 0.2, session_date="2024-06-01 00:00:00"),
            _row("memory.set:k", 0, "k", 0.3),
            _row("s1", 1, "own", 0.4),
            _row("s6", 0, "gone", 0.5),
            _row("s7", 0, "", 0.6),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    assert {h.memory_key: h.source_class for h in hits} == {
        "chunk:s1:0": "external",
        "chunk:s2:0": "external",
        "chunk:memory.set:k:0": "imported",
        "chunk:s1:1": "",
        "chunk:s6:0": "imported",
        "chunk:s7:0": "imported",
    }
    assert {h.memory_key: h.repeats_unattested_external for h in hits} == {
        "chunk:s1:0": False,
        "chunk:s2:0": False,
        "chunk:memory.set:k:0": True,
        "chunk:s1:1": False,
        "chunk:s6:0": False,
        "chunk:s7:0": False,
    }


@pytest.mark.asyncio
async def test_clickhouse_chunk_statements_read_the_parent_classes_beside_their_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On ClickHouse the parent-date join reads the classes of each parent key's live rows
    too, and stage 2 and the neighbour statement select them with each chunk's trace: no
    statement of its own."""
    from server.memory.app.retrieval.chunks import _chunk_neighbor_sql

    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5)

    assert len(ch.query_all_calls) == 2
    _sql1, (sql2, _p2) = ch.query_all_calls
    assert "groupUniqArray(source_class) AS parent_classes" in sql2
    assert "pd.parent_classes AS parent_classes" in sql2
    assert "countIf(source_class = 'external' AND verified = 0) > 0" in sql2
    assert "AS parent_unattested_external" in sql2
    assert "pd.parent_unattested_external AS parent_unattested_external" in sql2
    # the candidate branch, the window branch and the statement over them
    assert sql2.count("c.source_url AS source_url") == 3
    query = _q(entity_filter=[], query_text="harbor binoculars")
    for source in ("session", "parent"):
        monkeypatch.setattr(
            "server.memory.app.retrieval.chunks.settings.memory_search_chunk_date_source", source
        )
        sql, _params = _chunk_neighbor_sql([("s1", 3)], q=query, base_params={**_p2})
        assert "pd.parent_classes AS parent_classes" in sql
        assert "groupUniqArray(source_class) AS parent_classes" in sql
        assert "countIf(source_class = 'external' AND verified = 0) > 0" in sql
        assert "pd.parent_unattested_external AS parent_unattested_external" in sql
        assert "c.source_url AS source_url" in sql


@pytest.mark.asyncio
async def test_a_clickhouse_chunk_hit_and_its_neighbour_name_their_class() -> None:
    """A chunk hit and a neighbour pulled in beside it name the copied class of the
    strictest of their parent key's rows and their own trace."""
    ch = StubCH()
    okf = "okf:sessions/s4.md"
    ch.query_all_returns += [
        [_cand(s, 0, p, d) for s, p, d in [("s1", "p", 0.1), ("s2", "q", 0.2), ("s3", "r", 0.3)]]
        + [_cand("s4", 0, "o", 0.35)],
        [
            _row(
                "s1",
                0,
                "p",
                0.1,
                parent_classes=["external", "imported"],
                parent_unattested_external=1,
            ),
            _row("s2", 0, "q", 0.2, parent_classes=["extracted", "asserted"], source_url="x"),
            _row("s3", 0, "r", 0.3, parent_classes=[]),
            _row("s4", 0, "o", 0.35, parent_classes=["asserted"], source_url=okf),
            _row("s1", 1, "p", 0.4, is_neighbor=1, parent_classes=["external"]),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    assert {h.memory_key: h.source_class for h in hits} == {
        "chunk:s1:0": "imported",
        "chunk:s2:0": "",
        "chunk:s3:0": "imported",
        "chunk:s4:0": "imported",
        "chunk:s1:1": "external",
    }
    assert [h.memory_key for h in hits if h.repeats_unattested_external] == ["chunk:s1:0"]


@pytest.mark.asyncio
async def test_the_parent_heads_read_names_each_key_s_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append(sql)
        return [
            {
                "kind": "key",
                "memory_key": "p",
                "temporal_anchor": datetime(2025, 1, 2),
                "valid_at": None,
                "classes": ["external", "imported"],
                "unattested_external": True,
            }
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    read = await pg_memory.parent_heads(
        "o", "n", [], ["p"], agent=None, user_id=None, session_id=None, session_ids=[], run_id=None
    )

    assert read.key_heads == {
        "p": pg_memory.KeyHeads(datetime(2025, 1, 2), None, ("external", "imported"), True)
    }
    (sql,) = calls
    assert "array_agg(DISTINCT coalesce(c.row->>'source_class', ''))" in sql
    # an `external` head that does not attest its content, as `trust.attests` reads it
    assert "       coalesce(bool_or(c.row->>'source_class' = 'external'" in sql
    assert "NOT coalesce(bool_or" not in sql
    assert "AND NOT coalesce(coalesce(c.row->>'verified_by', '') <> ''" in sql
    assert "c.row->>'verified_sha256' = c.content_sha256, false))" in sql
    assert "NULL::boolean AS unattested_external" in sql


@pytest.mark.asyncio
async def test_a_chunk_is_judged_by_its_parent_s_head_in_the_namespace_it_is_stored_in(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each parent identity has a head in the namespace and one in its shadow, a head the
    reader's labels hide read as deleted. A chunk is judged by its parent's head in the
    namespace the chunk is stored in alone, so a head under the other name moves nothing:
    s1's chunk in the namespace stays beside a hidden kept version in the shadow, s2's
    chunk in the shadow is dropped for its hidden head there though the namespace's head is
    live, s3's in the shadow stays beside the namespace's head its labelled write retired,
    and s4's in the namespace, as an imported chunk naming a row stored apart, has no head
    there and stays. Fails when a head under the other name is read for a chunk, where s1,
    s3 and s4 are dropped, or when every chunk is judged in the namespace, where s2
    stays."""
    from server.core import label_scope

    shadow = naming.shadow_of("ns")
    stored = {
        ("clickhouse", "ns", "bot", "u", "s1", "kept"): False,
        ("clickhouse", shadow, "bot", "u", "s1", "kept"): True,
        ("clickhouse", "ns", "bot", "u", "s2", "hid"): False,
        ("clickhouse", shadow, "bot", "u", "s2", "hid"): True,
        ("clickhouse", "ns", "bot", "u", "s3", "apart"): True,
        ("clickhouse", shadow, "bot", "u", "s3", "apart"): False,
        ("clickhouse", shadow, "bot", "u", "s4", "there"): True,
    }

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked = set(zip(*args[:6], strict=True))
        columns = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
        return [
            {
                "kind": "head",
                **dict(zip(columns, key, strict=True)),
                "status": "active",
                "deleted": deleted,
            }
            for key, deleted in stored.items()
            if key in asked
        ]

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(targets), org=org, shadows={shadow: (7,)})

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(label_scope, "scope", scope)
    ch = StubCH()
    ch.query_all_returns += [
        [
            _cand("s1", 0, "kept", 0.1),
            _cand("s2", 0, "hid", 0.2, namespace=shadow),
            _cand("s3", 0, "apart", 0.3, namespace=shadow),
            _cand("s4", 0, "there", 0.4),
        ],
        [],
    ]
    await _leg(ch, top_k=5)

    _sql2, p2 = ch.query_all_calls[1]
    assert p2["cand_sess"] == ["s1", "s3", "s4"]


@pytest.mark.asyncio
async def test_a_failed_head_read_drops_the_leg(
    postgres: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.observability import degradations

    async def down(*args: Any, **kwargs: Any) -> Any:
        raise pg.PostgresUnavailableError("down")

    monkeypatch.setattr(pg_memory, "parent_heads", down)
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 0, "p", 0.1)]]
    with caplog.at_level(logging.WARNING, logger="server.memory.app.retrieval"):
        assert await _leg(ch, top_k=5) == []
    assert noted == ["chunk_leg_dropped"] and len(ch.query_all_calls) == 1
    # named as the Postgres read it was, not as a failed chunk statement
    assert [r.getMessage() for r in caplog.records] == [
        "chunk leg: parent heads read failed, chunk_leg_dropped: down"
    ]


# ---------------------------------------------------------------- both modes alike

_ORG, _NS, _MODEL = "o", "n", "m"
_SHADOW = naming.shadow_of(_NS)
# The reader of the both-modes cases: the namespace, and the shadow's label set 7.
_READER = LabelScope(targets=(_NS,), org=_ORG, shadows={_SHADOW: (7,)})
# The both-modes cases' top_k: the leg serves three times as many chunks.
_TOP_K = 3


def _vector(cos: float) -> str:
    """A 3072-wide vector at cosine `cos` from the query's first axis."""
    rest = ",".join(["0"] * 3070)
    return f"[{cos},{math.sqrt(1 - cos * cos)},{rest}]"


_QUERY = [1.0] + [0.0] * 3071

# (session, key, status, deleted, temporal_anchor, valid_at); user 'u' unless blank
_PARENTS = [
    ("s1", "live", "active", False, "2025-01-02 03:04:05", "2025-01-03 00:00:00"),
    ("s1", "gone1", "superseded", False, None, None),
    ("s2", "gone", "superseded", False, None, None),
    ("s4", "deleted", "active", True, None, None),
    ("s5", "live2", "active", False, "2025-02-01 00:00:00", None),
    ("s6", "blank", "rejected", False, None, None),
    ("s7", "dup", "duplicate", False, None, None),
    ("s8", "near", "active", False, None, None),
    # the memory.set row whose value was cut into the chunks of session memory.set:setkey
    ("s11", "setkey", "active", False, "2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    # a key held in three sessions: the chunk of s10 takes the newest live copy's dates
    ("s10", "shared", "active", False, "2025-04-01 00:00:00", None),
    ("s12", "shared", "superseded", False, "2025-05-01 00:00:00", "2025-05-02 00:00:00"),
    ("s13", "shared", "active", True, "2025-06-01 00:00:00", "2025-06-02 00:00:00"),
    # an undated external row beside the imported memory.set row: no date moves
    ("s14", "setkey", "active", False, None, None),
]
# (session, index, parent, cosine, user)
_CHUNKS = [
    ("s2", 0, "gone", 0.99, "u"),
    ("s4", 0, "deleted", 0.985, "u"),
    ("s7", 0, "dup", 0.98, "u"),
    ("s6", 0, "blank", 0.975, ""),  # a blank user matches its parent's '-'
    ("s1", 0, "live", 0.97, "u"),
    # far enough that only the window read meets its retired parent
    ("s1", 1, "gone1", 0.1, "u"),
    ("memory.set:setkey", 0, "setkey", 0.965, "u"),
    ("s3", 0, "orphan", 0.96, "u"),
    ("s10", 0, "shared", 0.955, "u"),
    ("s5", 0, "live2", 0.95, "u"),
    ("s8", 0, "near", 0.94, "u"),
    # enough of them above s1:1 that stage 1's second run stops before it
    *[("s9", i, "orphan", 0.3 - 0.008 * i, "u") for i in range(25)],
]


# The parents stored in the namespace's shadow, beside those of `_PARENTS`: (session, key,
# label set, temporal_anchor), each active, of user 'u'. The reader of
# `test_both_modes_serve_the_same_chunks` reads the shadow's set 7 alone. s8's `near` is a
# person's kept version under set 9 beside the shared row of `_PARENTS`, whose chunk is
# served whatever the kept version says. s16's `hid`, under set 9 too, is the parent of a
# chunk stored with it in the shadow under set 7, which is dropped for it. s17's `open`,
# under set 7, is its key's one row and the parent of a chunk stored with it under set 7,
# which is served and takes its date.
_SHADOW_PARENTS = [
    ("s8", "near", 9, "2025-07-01 00:00:00"),
    ("s16", "hid", 9, None),
    ("s17", "open", 7, "2025-08-01 00:00:00"),
]
# (session, index, parent, cosine, label set) of the chunks stored in the shadow, user 'u'
_SHADOW_CHUNKS = [("s16", 0, "hid", 0.992, 7), ("s17", 0, "open", 0.945, 7)]


# What the leg serves of them at `_TOP_K`, in both modes. A chunk whose session has no
# digest takes the newest live dates of its parent's key over the rows the reader reads
# under either name: the set chunk and s10's chunk the newest of their keys' several
# rows, s17's chunk those of its key's one row, its parent in the shadow. s5's chunk
# takes its session digest's date. The orphans of s9 fill the rest.
_SERVED = [
    ("chunk:s1:0", "2025-01-02 03:04:05", "2025-01-03 00:00:00"),
    ("chunk:memory.set:setkey:0", "2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    ("chunk:s3:0", "", ""),
    ("chunk:s10:0", "2025-05-01 00:00:00", "2025-05-02 00:00:00"),
    ("chunk:s5:0", "2024-06-01 00:00:00", "2024-06-01 00:00:00"),
    ("chunk:s17:0", "2025-08-01 00:00:00", ""),
    ("chunk:s8:0", "", ""),
    ("chunk:s9:0", "", ""),
    ("chunk:s9:1", "", ""),
]


# The class of a parent row stored as other than `asserted`, by (session, key): s10's
# chunk takes the strictest of its key's live rows, and the deleted s13 row counts for none.
_CLASSES = {
    ("s11", "setkey"): "imported",
    ("s12", "shared"): "external",
    ("s13", "shared"): "imported",
    ("s14", "setkey"): "external",
}
# The class each chunk of `_SERVED` is served under, in both modes.
_SERVED_CLASSES = ["", "imported", "imported", "external", "", "", "", "imported", "imported"]
# The parent rows that attest their content, by (session, key). Only `external` rows count:
# s10's chunk is not held, since the external s12 row of its key attests and the unattested
# s10 row is Loom's own; the set chunk is held, since its key's external s14 row does not
# attest, though its imported s11 row does and it names `imported`; the orphans' parent
# has no row, and every other parent is Loom's own.
_ATTESTED = {("s12", "shared"), ("s11", "setkey")}
_SERVED_HELD = [False, True, False, False, False, False, False, False, False]


# A read bounded to these sessions reaches one row of each of the keys `setkey` and
# `shared`. What the leg serves it, in both modes, as (key, temporal_anchor, valid_at,
# class, held): the set chunk is not held, since the unattested external s14 row of its
# key lies outside the set, and s10's chunk takes the dates and the class of the s10 row
# alone, the newer external s12 row lying outside it too.
_SESSION_SET = ["memory.set:setkey", "s10", "s11"]
_SERVED_IN_SET = [
    ("chunk:memory.set:setkey:0", "2025-03-01 00:00:00", "2025-03-02 00:00:00", "imported", False),
    ("chunk:s10:0", "2025-04-01 00:00:00", "", "", False),
]


def _class(session: str, key: str) -> str:
    return _CLASSES.get((session, key), "asserted")


def _user(session: str) -> str:
    return "-" if session == "s6" else "u"


def _chunk_insert(
    session: str,
    index: int,
    parent: str,
    cos: float,
    user: str,
    stored: str = "",
    *,
    namespace: str = _NS,
    label_set: int = 0,
) -> str:
    """One chunk row in `namespace` under `label_set`, whose row stores the class `stored`:
    none unless a case names one."""
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, "
        "chunk_index, content_sha256, content, embedding, embedding_model, embedding_dim, "
        f"parent_memory_key, source_class, label_set_id) VALUES ('{_ORG}', '{namespace}', "
        f"'bot', '{user}', '{session}', {index}, repeat('a', 64), "
        f"'harbor binoculars {session} {index}', {_vector(cos)}, '{_MODEL}', 3072, "
        f"'{parent}', '{stored}', {label_set})"
    )


def _setup(stored: dict[tuple[str, int], str] | None = None) -> list[str]:
    """The fixture's statements; `stored` names the class a chunk's row stores, by its
    session and index."""

    def when(text: str | None) -> str:
        return f"'{text}'" if text else "NULL"

    out = [
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_chunks"),
        ddl("memory_embeddings"),
        ddl("session_summaries"),
    ]
    parents = [(_NS, *parent, 0) for parent in _PARENTS] + [
        (_SHADOW, session, key, "active", False, anchor, None, label_set)
        for session, key, label_set, anchor in _SHADOW_PARENTS
    ]
    for ns, session, key, status, deleted, anchor, valid, label_set in parents:
        identity = f"'{_ORG}', '{ns}', 'bot', '{_user(session)}', '{session}', '{key}'"
        tomb = "'2025-01-01 00:00:00'" if deleted else "NULL"
        out.append(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_type, value, status, tombstoned_at, temporal_anchor, valid_at, "
            f"label_set_id) VALUES ({identity}, 'semantic', 'v', '{status}', {tomb}, "
            f"{when(anchor)}, {when(valid)}, {label_set})"
        )
        out.append(
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding, "
            "embedding_model, embedding_dim, status, tombstoned_at, temporal_anchor, valid_at, "
            f"source_class, verified, label_set_id) VALUES ({identity}, 'semantic', 'private', "
            f"'v', {_vector(0.1)}, {_vector(0.1)}, '{_MODEL}', 3072, '{status}', {tomb}, "
            f"{when(anchor)}, {when(valid)}, '{_class(session, key)}', "
            f"{int((session, key) in _ATTESTED)}, {label_set})"
        )
    out.extend(
        _chunk_insert(*chunk, stored=(stored or {}).get((chunk[0], chunk[1]), ""))
        for chunk in _CHUNKS
    )
    out.extend(
        _chunk_insert(session, index, parent, cos, "u", namespace=_SHADOW, label_set=label_set)
        for session, index, parent, cos, label_set in _SHADOW_CHUNKS
    )
    # The digest of `s5`, stored under the agent and the user of that session's chunks.
    out.append(
        "INSERT INTO loom.session_summaries (org, namespace, agent, user_id, session_id, "
        "summary_text, summary_embedding, embedding_model, embedding_dim, valid_at) VALUES "
        f"('{_ORG}', '{_NS}', 'bot', 'u', 's5', 'd', {_vector(0.1)}, '{_MODEL}', 3072, "
        "'2024-06-01 00:00:00')"
    )
    return out


def _fixture_heads() -> _Heads:
    """The fixture's heads by namespace and identity, as the read of the reader of
    `_READER` answers them: a head of a label set it does not read is deleted."""

    def at(text: str | None) -> datetime | None:
        return datetime.fromisoformat(text) if text else None

    heads = {
        (_NS, "bot", _user(session), session, key): _head(
            status,
            deleted=deleted,
            anchor=at(anchor),
            valid=at(valid),
            source_class=_class(session, key),
            attested=(session, key) in _ATTESTED,
        )
        for session, key, status, deleted, anchor, valid in _PARENTS
    }
    for session, key, label_set, anchor in _SHADOW_PARENTS:
        read = label_set in _READER.shadows[_SHADOW]
        heads[_SHADOW, "bot", "u", session, key] = _head(deleted=not read, anchor=at(anchor))
    return _Heads(heads)


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_both_modes_serve_the_same_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each mode's statements over the fixture, for a reader of the shadow's set 7. A chunk
    is judged by its parent in the namespace it is stored in: s8's chunk is served though a
    kept version of its parent the reader does not read sits in the shadow, whose date it
    does not take, s16's chunk in the shadow is dropped for its parent's hidden head there,
    and s17's chunk in the shadow is served for its parent's head there, which the reader's
    set 7 admits, and takes the date of its key's one row, that parent. Fails when the two
    modes serve different chunks, when a parent's head under the other name drops a chunk,
    when a chunk in the shadow is judged in the namespace, or when a head the reader's sets
    admit reads as hidden."""
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    ch = RecordedCH(*_setup())
    q = _q(
        org=_ORG,
        namespace=_NS,
        embedding_model=_MODEL,
        query_vec=_QUERY,
        entity_filter=[],
        query_text="harbor binoculars",
        top_k=_TOP_K,
        label=_READER,
    )

    async def served() -> list[tuple[str, str, str, float, str, bool | None]]:
        hits = await _search_memory_chunks(ch, q, {"q": _QUERY})
        return [
            (
                h.memory_key,
                h.temporal_anchor,
                h.valid_at,
                round(h.rank_score, 5),
                h.source_class,
                h.repeats_unattested_external,
            )
            for h in hits
        ]

    on_clickhouse = await served()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    heads = _fixture_heads()
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    postgres_run = len(ch.answers)
    on_postgres = await served()

    assert on_postgres == on_clickhouse
    assert [(key, anchor, valid) for key, anchor, valid, *_ in on_clickhouse] == _SERVED
    assert [cls for *_, cls, _ in on_clickhouse] == _SERVED_CLASSES
    assert [held for *_, held in on_clickhouse] == _SERVED_HELD
    # Stage 1's first eighteen held five unserved parents, so it ran again at thirty-six,
    # which met no new parent and stopped above the window row s1:1; that row's parent,
    # which is retired, was judged in one read after the windows. Stage 1's statements are
    # those before stage 2, which binds the candidates (`cand_sess`).
    _, second = [rows for _sql, sent, rows in ch.answers[postgres_run:] if "cand_sess" not in sent]
    assert "gone1" not in {r["parent_memory_key"] for r in second}
    assert len(heads.reads) == 2
    assert heads.reads[1] == [(_NS, "bot", "u", "s1", "gone1")]


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_both_modes_date_and_class_a_chunk_by_its_parents_rows_inside_the_reads_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each mode's statements over the fixture of `test_both_modes_serve_the_same_chunks`,
    for a read bounded to `_SESSION_SET`. Fails when a row of a parent key in a session
    outside the set dates, classes or holds a chunk the read serves, or when the two modes
    serve different chunks."""
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    ch = LocalCH(*_setup())
    q = _q(
        org=_ORG,
        namespace=_NS,
        embedding_model=_MODEL,
        query_vec=_QUERY,
        entity_filter=[],
        query_text="harbor binoculars",
        top_k=_TOP_K,
        label=_READER,
        session_ids=_SESSION_SET,
    )

    async def served() -> list[tuple[str, str, str, str, bool | None]]:
        hits = await _search_memory_chunks(ch, q, {"q": _QUERY})
        return [
            (
                h.memory_key,
                h.temporal_anchor,
                h.valid_at,
                h.source_class,
                h.repeats_unattested_external,
            )
            for h in hits
        ]

    on_clickhouse = await served()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "parent_heads", _fixture_heads())
    assert await served() == on_clickhouse == _SERVED_IN_SET


def _copied_turn(
    session: str,
    index: int,
    turn: int,
    stored: str,
    *,
    sha: str = "a",
    stored_under: tuple[str, str, str] | None = None,
) -> list[str]:
    """Evidence turn `turn`, stored under the class `stored`, and the link that says the
    chunk `chunk:<session>:<index>`, whose text hashes to `sha` repeated, copies it. The
    turn is stored under the agent, the user and the session `stored_under`: those of
    the fixture's chunks in `session` unless a case names others."""
    evidence_id = f"00000000-0000-0000-0000-{turn:012x}"
    agent, user, turn_session = stored_under or ("bot", _user(session), session)
    return [
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id, "
        "session_id, role, content, content_sha256, source_class) VALUES "
        f"('{evidence_id}', '{_ORG}', '{_NS}', '{agent}', '{user}', '{turn_session}', "
        f"'user', 'said', '', '{stored}')",
        "INSERT INTO loom.memory_chunk_sources (org, namespace, session_id, chunk_index, "
        "content_sha256, memory_key, evidence_id) VALUES "
        f"('{_ORG}', '{_NS}', '{session}', {index}, repeat('{sha}', 64), '', '{evidence_id}')",
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("row", "turn", "hold", "held"),
    [
        ("", "external", True, (True, True)),
        ("", "extracted", True, (False, True)),
        ("", "external", False, (False, False)),
        ("external", "extracted", True, (True, True)),
        ("extracted", "external", True, (False, False)),
    ],
    ids=["external_turn", "own_turn", "hold_off", "external_row", "own_row"],
)
async def test_both_modes_hold_a_chunk_by_its_row_s_class_else_the_turns_it_copies(
    monkeypatch: pytest.MonkeyPatch, row: str, turn: str, hold: bool, held: tuple[bool, bool]
) -> None:
    """Each mode's statements over the fixture of `test_both_modes_serve_the_same_chunks`,
    where the parent key of `chunk:s3:0` has no row and `chunk:s1:0` has a live parent of
    Loom's own text; both rows store the class `row`, `chunk:s3:0` copies a turn that
    stores `turn` and `chunk:s1:0` an `external` turn. `held` is whether each is held.

    While memory.ask's pool holds `external` rows out, a chunk whose row stores no class
    is held when a turn it copies stores `external`, with a live parent too, and served
    as it is when its turns store another class. A chunk whose row stores `external` is
    held whatever its turns and its parent store. One whose row stores `extracted` is
    served though a link at its session and index names an `external` turn: that link
    can be another request's, and the row is the record of its own. With the hold off
    every chunk is served. Fails when a chunk is not held by its row's class, when a
    chunk without a class that copies an `external` turn is not held, or when the two
    modes hold different chunks."""
    from server.memory.app.retrieval.chunks import _search_memory_chunks
    from server.memory.domain import probation

    ch = LocalCH(
        *_setup({("s3", 0): row, ("s1", 0): row}),
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        *_copied_turn("s3", 0, 1, turn),
        *_copied_turn("s1", 0, 2, "external"),
    )
    q = _q(
        org=_ORG,
        namespace=_NS,
        embedding_model=_MODEL,
        query_vec=_QUERY,
        entity_filter=[],
        query_text="harbor binoculars",
        top_k=_TOP_K,
        label=_READER,
    )

    async def served() -> list[tuple[str, bool | None]]:
        with probation.holding_out(hold):
            hits = await _search_memory_chunks(ch, q, {"q": _QUERY})
        return [(h.memory_key, h.repeats_unattested_external) for h in hits]

    on_clickhouse = await served()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "parent_heads", _fixture_heads())
    on_postgres = await served()

    assert on_postgres == on_clickhouse
    # `chunk:s1:0` is the first chunk served and `chunk:s3:0` the third; no other changes.
    expected = [held[1], _SERVED_HELD[1], held[0], *_SERVED_HELD[3:]]
    assert on_clickhouse == list(zip([key for key, *_ in _SERVED], expected, strict=True))


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_external_turn_holds_each_unclassed_chunk_of_its_session_and_index() -> None:
    """A link names its chunk by session and index, and each request numbers its chunks
    from 0. So the `external` turn one request's chunk copies also holds the chunk
    without a class another request of the session wrote at that index, which copies a
    turn of Loom's own class; the chunk at the next index, which copies no `external`
    turn, is served. Fails when the read holds a chunk at another index, or tells apart
    two chunks their links name alike."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    ch = LocalCH(
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        *_copied_turn("s9", 0, 1, "extracted"),
        *_copied_turn("s9", 0, 2, "external", sha="b"),
        *_copied_turn("s9", 1, 3, "extracted"),
    )
    rows = [_unclassed_row("s9", 0), _unclassed_row("s9", 1)]
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(rows, org=_ORG, namespace=_NS, ch=ch)
    assert [bool(r.get("parent_unattested_external")) for r in judged] == [True, False]


def _unclassed_row(session: str, index: int, *, user: str | None = None) -> dict[str, Any]:
    """A chunk row without a class as the leg reads it, written by the agent `bot` and
    `user`: the user of the fixture's chunks in `session` unless a case names another."""
    return {
        "memory_key": f"chunk:{session}:{index}",
        "namespace": _NS,
        "agent": "bot",
        "user_id": _user(session) if user is None else user,
        "parent_classes": [],
    }


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("stored", ["external", "extracted"])
@pytest.mark.parametrize(
    ("stored_under", "row_user", "reads"),
    [
        (("bot", "u", "s9"), "u", 1),
        (("other", "u", "s9"), "u", 2),
        (("bot", "u", "s9:1"), "u", 2),
        (("bot", "u", "s9"), "-", 2),
    ],
    ids=["its_row_s_writer", "another_agent", "a_longer_session", "a_row_under_no_user"],
)
async def test_a_turn_not_stored_under_its_chunk_s_row_is_read_by_its_id(
    stored_under: tuple[str, str, str], row_user: str, reads: int, stored: str
) -> None:
    """A capture stores a chunk and the turns it copies under one agent, user and
    session, so the turns of `chunk:s9:0` are first read under the writer of its row:
    one statement when the turn is stored there. A turn stored elsewhere is not found
    by it and is read once more, by its id: a turn another agent's request linked at
    the same session and index, and the turns of a chunk a retry on a build without
    the column cut again, which stored the chunk under the first field of its session
    (`s9` for `s9:1`) and under no user when its turns had several. Either way the
    chunk is held when the turn stores `external` and served when it stores
    `extracted`, and a second pass of the same ask reads nothing. Fails when a chunk
    whose turn is stored under another writer or session than its row is served though
    the turn is `external`, or when a chunk whose turns are all under its row's writer
    costs the read by id."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    ch = RecordedCH(
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        *_copied_turn("s9", 0, 1, stored, stored_under=stored_under),
    )
    held = stored == "external"
    with probation.holding_out(True):
        for _ in range(2):
            rows = [_unclassed_row("s9", 0, user=row_user)]
            judged = await lookups.held_by_copied_turns(rows, org=_ORG, namespace=_NS, ch=ch)
            assert [bool(r.get("parent_unattested_external")) for r in judged] == [held]
        assert probation.copied_turn_holds() == {(_NS, "s9", 0): held}
    assert len(ch.answers) == reads
    assert ["writers" in params for _sql, params, _rows in ch.answers] == [True, False][:reads]


def _link(session: str, index: int, turn: int | None, key: str = "") -> str:
    """A link at `chunk:<session>:<index>` under the memory key `key` that names evidence
    turn `turn`, or no turn."""
    evidence_id = "NULL" if turn is None else f"'00000000-0000-0000-0000-{turn:012x}'"
    return (
        "INSERT INTO loom.memory_chunk_sources (org, namespace, session_id, chunk_index, "
        "content_sha256, memory_key, evidence_id) VALUES "
        f"('{_ORG}', '{_NS}', '{session}', {index}, repeat('c', 64), '{key}', {evidence_id})"
    )


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("nulls", [False, True], ids=["join_use_nulls=0", "join_use_nulls=1"])
@pytest.mark.parametrize(
    ("more", "counted", "held"),
    [
        ([_link("s9", 0, None)], (1, 1), False),
        ([_link("s9", 0, 1, "k2")], (2, 2), False),
        (
            _copied_turn("s9", 0, 2, "external", sha="b", stored_under=("other", "u", "s9")),
            (2, 1),
            True,
        ),
    ],
    ids=["a_link_that_names_no_turn", "a_turn_linked_under_two_keys", "a_turn_stored_elsewhere"],
)
async def test_the_keyed_read_counts_the_links_that_name_a_turn_and_the_turns_it_found(
    more: list[str], counted: tuple[int, int], held: bool, nulls: bool
) -> None:
    """`chunk:s9:0` copies turn 1, stored `extracted` under the writer of its row, and
    has one more link. The keyed read answers how many of the chunk's links name a turn
    and how many of those turns it found, and the read by id follows only when a turn
    was not found: not for a link that names no turn, nor for the same turn linked under
    a second memory key, and once for a turn stored under another agent, which holds the
    chunk because it stores `external`. The filter on the link's own column decides the
    counts, so they are the same under a server profile whose joins fill NULL. Fails
    when a link that names no turn is counted, or counted as a turn not found, which
    costs the read by id on every ask of such a chunk."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    ch = RecordedCH(
        *(["SET join_use_nulls = 1"] if nulls else []),
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        *_copied_turn("s9", 0, 1, "extracted"),
        *more,
    )
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(
            [_unclassed_row("s9", 0)], org=_ORG, namespace=_NS, ch=ch
        )
    assert [bool(r.get("parent_unattested_external")) for r in judged] == [held]
    (keyed,) = ch.answers[0][2]
    assert (int(keyed["links"]), int(keyed["found"])) == counted
    assert len(ch.answers) == (2 if counted[1] < counted[0] else 1)


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_keyed_read_answers_no_null_for_a_chunk_none_of_whose_turns_it_found() -> None:
    """`chunk:s9:0` copies one turn, stored under another agent than its row's, so the
    keyed read finds none of its turns. Under a server profile whose joins fill NULL the
    statement still answers the chunk as not held with no turn found, in the types it
    answers a found turn in, since it pins `join_use_nulls = 0`; the read by id then
    holds the chunk. Fails when the keyed row's `held` is NULL under such a profile."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    ch = RecordedCH(
        "SET join_use_nulls = 1",
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        *_copied_turn("s9", 0, 1, "external", stored_under=("other", "u", "s9")),
    )
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(
            [_unclassed_row("s9", 0)], org=_ORG, namespace=_NS, ch=ch
        )
    (keyed,) = ch.answers[0][2]
    assert keyed["held"] is not None
    assert (int(keyed["held"]), int(keyed["links"]), int(keyed["found"])) == (0, 1, 0)
    assert [bool(r.get("parent_unattested_external")) for r in judged] == [True]


@pytest.mark.asyncio
async def test_a_chunk_the_call_holds_no_row_of_costs_no_read_by_id() -> None:
    """The keyed read answers each namespace of the call for each session and index of
    it, so over rows of two namespaces it can answer a chunk no row of the call names.
    Such a chunk with a turn not found is not read by id. Fails when the read by id,
    which reads the id of every turn of the namespaces, is sent for a chunk the call
    holds no row of."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    def answer(namespace: str, session: str, index: int, found: int) -> dict[str, Any]:
        chunk = {"namespace": namespace, "session_id": session, "chunk_index": index}
        return {**chunk, "held": 0, "links": 1, "found": found}

    sent: list[dict[str, Any]] = []

    class _KeyedCH(StubCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(dict(params or {}))
            # The call's two chunks, each turn found, and the chunk of `other` at the
            # first row's session and index, which the call did not ask about.
            return [
                answer(_NS, "s9", 0, 1),
                answer("other", "s8", 1, 1),
                answer("other", "s9", 0, 0),
            ]

    ch = _KeyedCH()
    rows = [_unclassed_row("s9", 0), {**_unclassed_row("s8", 1), "namespace": "other"}]
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(rows, org=_ORG, namespace=_NS, ch=ch)
    assert [bool(r.get("parent_unattested_external")) for r in judged] == [False, False]
    assert [sorted(params["nss"]) for params in sent] == [sorted([_NS, "other"])]


@pytest.mark.asyncio
async def test_a_chunk_row_that_names_no_writer_fails_the_read_of_its_turns() -> None:
    """The read of a chunk's turns is keyed on the writer of its row. A row that carries
    none would be read under no writer and served as not held, so it fails the read, and
    its caller serves none of the rows the read was for or holds them. Fails when such a
    row is classed."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    row = {"memory_key": "chunk:s9:0", "namespace": _NS, "parent_classes": []}
    with probation.holding_out(True), pytest.raises(KeyError):
        await lookups.held_by_copied_turns([row], org=_ORG, namespace=_NS, ch=StubCH())


class _CopiedTurnsCH(StubCH):
    """A `StubCH` that answers the read of the turns chunks copy with `external`, the
    chunks that copy an `external` turn stored under the writer of their row, or fails
    it when `external` is None."""

    def __init__(self, external: list[tuple[str, int]] | None) -> None:
        super().__init__()
        self.external = external
        self.copied: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        if "loom.memory_chunk_sources" not in sql:
            return await super().query_all(sql, params, **kw)
        self.copied.append(dict(params or {}))
        if self.external is None:
            raise RuntimeError("down")
        return [
            {
                "namespace": "ns",
                "session_id": session,
                "chunk_index": index,
                "held": 1,
                "links": 1,
                "found": 1,
            }
            for session, index in self.external
        ]


def _window_rows(postgres: bool, window: str = "") -> list[Any]:
    """Stage 2's rows: `chunk:s1:0`, whose row stores `extracted` and whose parent `live`
    has a row of Loom's own text, and its window row `chunk:s1:1`, whose row stores the
    class `window` and whose parent `orphan` has no row, as each mode's statement
    returns them."""
    rows = [
        _row("s1", 0, "live", 0.1, source_class="extracted"),
        _row("s1", 1, "orphan", 0.15, is_neighbor=1, source_class=window),
    ]
    if not postgres:
        rows[0].update(parent_classes=["asserted"], parent_unattested_external=0)
        rows[1].update(parent_classes=[], parent_unattested_external=0)
    return rows


@pytest.fixture(params=[False, True], ids=["clickhouse", "postgres"])
def either_mode(request: Any, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Each authority in turn; under Postgres the parent `live` has a head."""
    if request.param:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        heads = _Heads({("ns", "bot", "u", "s1", "live"): _head()})
        monkeypatch.setattr(pg_memory, "parent_heads", heads)
    return bool(request.param)


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", [True, False], ids=["hold_on", "hold_off"])
async def test_a_window_row_without_a_class_is_held_by_the_turns_it_copies(
    either_mode: bool, hold: bool
) -> None:
    """A window row is classed as a candidate is. While memory.ask's pool holds `external`
    rows out, the leg reads the turns its chunks without a class copy in one keyed read
    per set of rows, and none for a set whose rows all store a class: here none for the
    candidate and one for its window row, which is held. With the hold off the leg
    reads no link."""
    from server.memory.domain import probation

    ch = _CopiedTurnsCH([("s1", 1)])
    ch.query_all_returns += [[_cand("s1", 0, "live", 0.1)], _window_rows(either_mode)]
    with probation.holding_out(hold):
        hits = await _leg(ch, top_k=5)

    assert [(h.memory_key, h.repeats_unattested_external) for h in hits] == [
        ("chunk:s1:0", False),
        ("chunk:s1:1", hold),
    ]
    assert [(read["nss"], read["chunks"]) for read in ch.copied] == (
        [(["ns"], [("s1", 1)])] if hold else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["external", "extracted"])
async def test_the_leg_reads_no_turn_for_rows_that_store_a_class(
    either_mode: bool, stored: str
) -> None:
    """Under the hold a set of rows that all store a class is judged with no read of
    their links: the window row is held when its row stores `external` and served when
    it stores `extracted`, and a read that would fail is never sent."""
    from server.memory.domain import probation

    ch = _CopiedTurnsCH(None)
    ch.query_all_returns += [[_cand("s1", 0, "live", 0.1)], _window_rows(either_mode, stored)]
    with probation.holding_out(True):
        hits = await _leg(ch, top_k=5)

    assert [(h.memory_key, h.repeats_unattested_external) for h in hits] == [
        ("chunk:s1:0", False),
        ("chunk:s1:1", stored == "external"),
    ]
    assert ch.copied == []


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [True, False], ids=["window_row", "candidate"])
async def test_a_failed_read_of_the_copied_turns_drops_the_rows_it_would_class(
    either_mode: bool, monkeypatch: pytest.MonkeyPatch, window: bool
) -> None:
    """The class of a chunk without one whose turns could not be read is not known, so
    under the hold the leg serves none of the rows that read was for and notes it: the
    window rows (`chunk_windows_dropped`), or the candidates (`chunk_leg_dropped`)."""
    from server.memory.domain import probation
    from server.observability import degradations

    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))
    ch = _CopiedTurnsCH(None)
    rows = _window_rows(either_mode)
    if not window:
        # The chunk without a class is the candidate: the read for the candidates fails.
        rows = [{**rows[1], "chunk_index": 0, "memory_key": "chunk:s1:0", "is_neighbor": 0}]
    ch.query_all_returns += [[_cand("s1", 0, rows[0]["parent_memory_key"], 0.1)], rows]
    with probation.holding_out(True):
        hits = await _leg(ch, top_k=5)

    assert [h.memory_key for h in hits] == (["chunk:s1:0"] if window else [])
    assert noted == ["chunk_windows_dropped" if window else "chunk_leg_dropped"]
    assert len(ch.copied) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_neighbour_statement_dates_a_window_row_by_its_keys_rows_in_every_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The separate neighbour statement reads the parent side of its window rows' keys
    alone, by key and not by identity: a window row takes the newest dates and the classes
    of its key's live rows in every session, and its own session's digest first, also when
    its key is not its anchor's (s10:1, cut from `setkey`). A window row whose parent the
    read does not serve stays out (s1:1)."""
    from server.memory.app.retrieval.chunks import _chunk_neighbor_sql

    monkeypatch.setattr(
        "server.memory.app.retrieval.chunks.settings.memory_search_chunk_date_source", "session"
    )
    q = _q(
        org=_ORG,
        namespace=_NS,
        embedding_model=_MODEL,
        query_vec=_QUERY,
        entity_filter=[],
        query_text="harbor binoculars",
    )
    anchors = [("s10", 0), ("memory.set:setkey", 0), ("s5", 0), ("s1", 0)]
    params = {"q": _QUERY, "org": _ORG, "ns": _NS, "model": _MODEL}
    sql, bound = _chunk_neighbor_sql(anchors, q=q, base_params=params)
    # far from the query, so only the window of s10's anchor reads it
    rows = await LocalCH(*_setup(), _chunk_insert("s10", 1, "setkey", 0.05, "u")).query_all(
        sql, bound
    )

    assert sorted(
        (
            r["memory_key"],
            r["temporal_anchor"],
            r["valid_at"],
            sorted(r["parent_classes"]),
            int(r["parent_unattested_external"]),
        )
        for r in rows
    ) == [
        # the newest dates of the key's live rows: s11's, and s12's over s10's
        (
            "chunk:memory.set:setkey:0",
            "2025-03-01 00:00:00",
            "2025-03-02 00:00:00",
            ["external", "imported"],
            1,
        ),
        ("chunk:s10:0", "2025-05-01 00:00:00", "2025-05-02 00:00:00", ["asserted", "external"], 0),
        # the dates and classes of its own key's live rows, not of its anchor's key
        ("chunk:s10:1", "2025-03-01 00:00:00", "2025-03-02 00:00:00", ["external", "imported"], 1),
        ("chunk:s1:0", "2025-01-02 03:04:05", "2025-01-03 00:00:00", ["asserted"], 0),
        ("chunk:s5:0", "2024-06-01 00:00:00", "2024-06-01 00:00:00", ["asserted"], 0),
    ]


def test_the_postgres_neighbour_statement_joins_its_anchors_digests_alone(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the heads date the neighbour rows and name their classes, so the
    statement joins no parent side, and its digest side reads the anchors' sessions alone,
    among the digests of the read's agent."""
    from server.memory.app.retrieval.chunks import _chunk_neighbor_sql

    monkeypatch.setattr(
        "server.memory.app.retrieval.chunks.settings.memory_search_chunk_date_source", "session"
    )
    q = _q(entity_filter=[], query_text="harbor binoculars")
    base = {"q": q.query_vec, "org": q.org, "ns": q.namespace, "model": "m"}
    sql, params = _chunk_neighbor_sql([("s1", 3), ("s0", 0), ("s1", 9)], q=q, base_params=base)

    assert "loom.memory_embeddings" not in sql and "pd_memory_key" not in sql
    assert (
        "AND session_id IN {all_sess:Array(String)}\n              AND agent = {agent:String}\n"
        "            GROUP BY session_id"
    ) in sql
    assert params["all_sess"] == ["s0", "s1"] and params["agent"] == q.agent


# ---------------------------------------------------------------- include_usage


class _UsageCH:
    """ClickHouse for `_fill_hit_usage`: answers by statement, records each."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append(sql)
        if "FROM loom.memory FINAL" in sql:
            return self.rows
        if "memory_usage_events" in sql:
            return [{"namespace": "n", "mid": "a", "used_count": 2, "evidence_count": 1}]
        return []


_USAGE_ROW = {
    "namespace": "n",
    "memory_key": "k1",
    "mids": ["a", "b"],
    "pinned": 1,
    "evidence_count": 4,
    "reinforcement_base": 3,
}


async def _usage(monkeypatch: pytest.MonkeyPatch, ch: _UsageCH) -> Any:
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
    from server.memory.app.search import payload

    monkeypatch.setattr(payload, "get_client", lambda: ch)
    hit = _MemorySearchHit(
        memory_key="k1",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        namespace="n",
    )
    read = MemorySearchInput(
        org="o",
        namespace="n",
        query="q",
        include_usage=True,
        user_id="u1",
        session_id="s1",
        read_scope="own_session",
    )
    assert await payload._fill_hit_usage([hit], read, ["n"]) == 1
    return (hit.used_count, hit.evidence_count, hit.reinforcement_count, hit.pinned)


@pytest.mark.asyncio
async def test_postgres_usage_rows_come_from_the_heads(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []

    async def usage_rows(org: str, nss: Any, keys: Any, **scope: Any) -> Any:
        asked.append((org, nss, keys, scope))
        return [_USAGE_ROW]

    monkeypatch.setattr(pg_memory, "usage_rows", usage_rows)
    ch = _UsageCH([])
    served = await _usage(monkeypatch, ch)

    scope = {"agent": None, "user_id": "u1", "session_id": "s1", "session_ids": [], "run_id": None}
    assert asked == [("o", ["n"], ["k1"], scope)]
    assert not any("loom.memory FINAL" in sql for sql in ch.calls)
    assert any("memory_usage_events" in sql for sql in ch.calls)  # the ledger stays
    # what the ClickHouse statement's row gives
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert served == await _usage(monkeypatch, _UsageCH([_USAGE_ROW])) == (2, 4, 3, True)


@pytest.mark.asyncio
async def test_clickhouse_usage_rows_keep_their_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "usage_rows", no_postgres, raising=False)
    ch = _UsageCH([_USAGE_ROW])
    await _usage(monkeypatch, ch)
    rows_sql = ch.calls[0]
    assert "FROM loom.memory FINAL" in rows_sql
    assert "AND user_id = {user_id:String} AND session_id = {session_id:String}" in rows_sql


# ---------------------------------------------------------------- set-chunk values


@pytest.mark.asyncio
async def test_postgres_set_chunk_values_come_from_the_heads(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set chunk's value is its row's Postgres head's. Fails when a head the read's label
    scope leaves out gives one, which the ClickHouse statement's condition would not."""
    from server.memory.app.retrieval.pool import _row_values

    asked: list[Any] = []
    entry = "finance#0:default_label"

    def head(session_id: str, removed: list[str]) -> dict[str, Any]:
        return {
            "namespace": "ns",
            "agent": "bot",
            "user_id": "u",
            "session_id": session_id,
            "memory_key": "k",
            "value": "long value",
            "memory_type": "semantic",
            "reach_removed": removed,
        }

    async def heads_by_keys(keys: Any, **kwargs: Any) -> Any:
        asked.append(sorted(keys))
        # The second head carries a removal the read's label scope leaves out.
        return {k: head(k[4], [] if k[4] == "s1" else [entry]) for k in keys}

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    ch = StubCH()
    rows = [
        {"agent": "bot", "user_id": "u", "session_id": "s1", "memory_key": "k"},
        {"agent": "bot", "user_id": "u", "session_id": "s2", "memory_key": "k"},
    ]
    hiding = LabelScope(targets=("ns",), unheld={"ns": (entry,)})
    values = await _row_values(ch, _q(org="o", label=hiding), rows)

    assert ch.query_all_calls == []
    assert asked == [[("o", "ns", "bot", "u", "s1", "k"), ("o", "ns", "bot", "u", "s2", "k")]]
    assert values == {RowKey("ns", "bot", "u", "s1", "k"): ("long value", "semantic")}


@pytest.mark.asyncio
async def test_clickhouse_set_chunk_values_keep_their_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.retrieval.pool import _row_values

    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "heads_by_keys", no_postgres, raising=False)
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "agent": "bot",
                "user_id": "u",
                "session_id": "s1",
                "memory_key": "k",
                "value": "long value",
                "memory_type": "semantic",
            }
        ]
    )
    rows = [{"agent": "bot", "user_id": "u", "session_id": "s1", "memory_key": "k"}]
    values = await _row_values(ch, _q(org="o"), rows)

    ((sql, _params),) = ch.query_all_calls
    assert "FROM loom.memory FINAL" in sql
    assert values == {RowKey("ns", "bot", "u", "s1", "k"): ("long value", "semantic")}
