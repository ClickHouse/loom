"""Memory.related ranks on the columns that rank.

A candidate scan that read `substring(value, 1, 1200)` for every row sharing
an entity with the source would read tens of MB to return four hits. It reads
the key columns and `entities` only, keeps
the top_k, and fetches the winners' excerpts from the stored 2 KB preview
by their exact `(memory_id, version)` without FINAL.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.store import Identity
from server.memory.store.reads import CURRENT_ROWS, SERVED_ROWS, WILDCARD_KEY_ORDER
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_IDENT = Identity(org="o", namespace="n", agent="a", user_id="-", session_id="-")


def _select_list(sql: str) -> str:
    m = re.search(r"SELECT\s+(.*?)\s+FROM", sql, re.S)
    assert m, sql
    return m.group(1)


class _CH:
    def __init__(self) -> None:
        self.sqls: list[str] = []
        self.params: list[dict[str, Any] | None] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sqls.append(sql)
        self.params.append(params)
        return {"entities": ["lane-1", "exporter"], "source_class": "imported"}

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sqls.append(sql)
        self.params.append(params)
        if "value_preview" in sql:
            # The stored preview: JSON with every non-ASCII character escaped.
            return [
                {"memory_id": "m2", "version": 5, "value_preview": '"second"'},
                {"memory_id": "m1", "version": 9, "value_preview": '"first, caf\\u00e9"'},
            ]
        return [
            {
                "memory_id": "m1",
                "memory_key": "k1",
                "memory_type": "semantic",
                "version": 9,
                "shared_entities": ["lane-1", "exporter"],
                "overlap_count": 2,
            },
            {
                "memory_id": "m2",
                "memory_key": "k2",
                "memory_type": "episodic",
                "version": 5,
                "shared_entities": ["lane-1"],
                "overlap_count": 1,
            },
        ]


@pytest.mark.asyncio
async def test_related_ranks_without_the_value_then_fetches_the_winners_previews() -> None:
    ch = _CH()
    ents, rows, source_row = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    assert ents == ["lane-1", "exporter"] and source_row["source_class"] == "imported"
    # each excerpt is cut from its preview as a search excerpt is, escapes read back
    assert [(r["memory_key"], r["content_excerpt"], r["overlap_count"]) for r in rows] == [
        ("k1", '"first, café"', 2),
        ("k2", '"second"', 1),
    ]
    source, rank, fetch = ch.sqls
    assert "SELECT entities" in source
    assert "FROM loom.memory FINAL" in rank and "hasAny(entities" in rank
    # what a search leaves out: a superseded, rejected, proposed or duplicate row, and one
    # past its expires_at or valid_to
    assert SERVED_ROWS in rank and CURRENT_ROWS in rank
    assert not re.search(r"\bvalue\b", _select_list(rank)), "the ranking scan reads no value column"
    assert "version" in _select_list(rank) and "memory_id" in _select_list(rank)
    # each hit and the source carry the class their text is fenced by
    assert "source_class" in _select_list(source) and "source_class" in _select_list(rank)
    # each source entity is a group a row shares once
    assert "arrayCount(g -> hasAny(entities, g)" in rank
    assert ch.params[1] is not None and ch.params[1]["groups"] == [["lane-1"], ["exporter"]]
    assert "FINAL" not in fetch and "value_preview" in fetch
    assert "(memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}" in fetch
    assert ch.params[2] is not None and ch.params[2]["pairs"] == [("m1", 9), ("m2", 5)]


@pytest.mark.asyncio
async def test_the_source_and_each_hit_carry_their_stored_namespace_and_label_columns() -> None:
    """Both statements admit the derived shadow's readable rows beside the target's: the
    run's record takes each served row's set and removals from these columns. Fails when
    either statement leaves one out, which records a shadow row as a plain target row."""

    class _Shadow(_CH):
        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            self.sqls.append(sql)
            return {
                "entities": ["lane-1"],
                "source_class": "",
                "namespace": "n~derived",
                "label_set_id": 7,
                "reach_removed": [],
            }

        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            rows = await super().query_all(sql, params)
            if "value_preview" in sql:
                return rows
            return [
                {**rows[0], "namespace": "n~derived", "label_set_id": 41, "reach_removed": []},
                {**rows[1], "namespace": "n", "label_set_id": 0, "reach_removed": ["e#4:x"]},
            ]

    ch: Any = _Shadow()  # answers the reads the statements make
    _, rows, source = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    for sql in ch.sqls[:2]:
        selected = {c.strip() for c in _select_list(sql).split(",")}
        assert {"namespace", "label_set_id", "reach_removed"} <= selected, sql
    assert (source["namespace"], source["label_set_id"]) == ("n~derived", 7)
    assert [(r["memory_key"], r["namespace"], r["label_set_id"]) for r in rows] == [
        ("k1", "n~derived", 41),
        ("k2", "n", 0),
    ]


@pytest.mark.asyncio
async def test_the_source_is_the_row_a_keyed_read_answers() -> None:
    """The source read orders as a keyed read does. A guard for a machine without the
    clickhouse binary, where the case that runs the read
    (`test_the_source_read_picks_the_row_memory_get_answers`) skips."""
    ch: Any = _CH()  # answers the reads the statements make
    await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    source = " ".join(ch.sqls[0].split())
    assert f"ORDER BY {' '.join(WILDCARD_KEY_ORDER.split())} LIMIT 1" in source


@pytest.mark.asyncio
async def test_related_with_no_candidates_issues_no_fetch() -> None:
    class _Empty(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            self.sqls.append(sql)
            return []

    ch = _Empty()
    ents, rows, _ = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    assert ents == ["lane-1", "exporter"] and rows == []
    assert len(ch.sqls) == 2  # source entities + the ranking scan


@pytest.mark.asyncio
async def test_two_identities_sharing_a_key_and_version_each_get_their_own_excerpt() -> None:
    """The entity pass stamps one version on every row of its batch, the same
    key under two agents included; the excerpts are keyed on memory_id."""

    class _Twin(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            self.sqls.append(sql)
            self.params.append(params)
            if "value_preview" in sql:
                return [
                    {"memory_id": "mb", "version": 7, "value_preview": '"agent b"'},
                    {"memory_id": "ma", "version": 7, "value_preview": '"agent a"'},
                ]
            return [
                {
                    "memory_id": mid,
                    "memory_key": "k",
                    "memory_type": "semantic",
                    "version": 7,
                    "shared_entities": ["lane-1"],
                    "overlap_count": 1,
                }
                for mid in ("ma", "mb")
            ]

    ch = _Twin()
    _, rows, _ = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    assert ch.params[2] is not None and ch.params[2]["pairs"] == [("ma", 7), ("mb", 7)]
    assert [r["content_excerpt"] for r in rows] == ['"agent a"', '"agent b"']


@pytest.mark.asyncio
async def test_a_hit_whose_excerpt_the_fetch_did_not_return_is_left_out() -> None:
    """The fetch omits a ranked pair when that version was merged away or erased after
    the scan. Fails when the hit is served with an empty excerpt, or when the hits around
    it lose their rank order."""

    class _Moved(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            self.sqls.append(sql)
            self.params.append(params)
            if "value_preview" in sql:
                return [
                    {"memory_id": "m3", "version": 3, "value_preview": '"third"'},
                    {"memory_id": "m1", "version": 9, "value_preview": '"first"'},
                ]
            return [
                {
                    "memory_id": mid,
                    "memory_key": key,
                    "memory_type": "semantic",
                    "version": version,
                    "shared_entities": ["lane-1"],
                    "overlap_count": overlap,
                }
                for mid, key, version, overlap in (
                    ("m1", "k1", 9, 3),
                    ("m2", "k2", 5, 2),
                    ("m3", "k3", 3, 1),
                )
            ]

    ch = _Moved()
    ents, rows, _ = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    assert ents == ["lane-1", "exporter"]
    assert ch.params[2] is not None and len(ch.params[2]["pairs"]) == 3
    assert [(r["memory_key"], r["content_excerpt"], r["overlap_count"]) for r in rows] == [
        ("k1", '"first"', 3),
        ("k3", '"third"', 1),
    ]


@pytest.mark.asyncio
async def test_a_long_preview_is_cut_to_1200_characters_once_its_escapes_read_back() -> None:
    """The fetch reads the stored preview whole and `build_excerpt` cuts it: 1200
    characters as a reader sees them, each escape one. Fails when the stored text is cut,
    which keeps fewer characters of a preview that holds escapes."""
    preview = '"' + "\\u00e9" * 100 + "x" * 1400 + '"'

    class _Long(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            self.sqls.append(sql)
            self.params.append(params)
            if "value_preview" in sql:
                return [{"memory_id": "m1", "version": 9, "value_preview": preview}]
            return [
                {
                    "memory_id": "m1",
                    "memory_key": "k1",
                    "memory_type": "semantic",
                    "version": 9,
                    "shared_entities": ["lane-1"],
                    "overlap_count": 1,
                }
            ]

    _, rows, _ = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=_Long(), scope=WHOLE_NAMESPACE
    )
    (excerpt,) = [r["content_excerpt"] for r in rows]
    assert excerpt == '"' + "é" * 100 + "x" * 1099 and len(excerpt) == 1200


@pytest.mark.asyncio
async def test_related_leaves_high_rows_out() -> None:
    # A 'high' row is readable by key only, not as another row's neighbour.
    ch = _CH()
    await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    scan = next(sql for sql in ch.sqls if "arrayIntersect" in sql)
    assert "sensitivity != 'high'" in scan


def _stored(*rows: tuple[str, str, int, str, list[str], int]) -> str:
    """One insert of `rows`, each (key, namespace, version, status, entities, label set)."""
    values = ", ".join(
        f"('o', '{ns}', 'a', '-', '-', '{key}', '0000000{i}-0000-0000-0000-000000000000',"
        f" 'semantic', '{key}', {version}, '{status}', {entities!r}, {set_id})"
        for i, (key, ns, version, status, entities, set_id) in enumerate(rows, 1)
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, memory_type, value, version, status, entities, label_set_id) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_source_read_picks_the_row_memory_get_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target and its shadow both hold the source's key: the read takes the row
    `memory.get` answers, a served row before any other, then the newest. A read that
    leaves the pick to the order rows come in takes the target's superseded row and fails
    on `('n', 0) != ('n~derived', 7)`."""
    shadow = shadow_of("n")

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    ch: Any = LocalCH(
        ddl("memory"),
        # One key superseded in the target at the higher version and active in its shadow,
        # in one part, where the target's row comes first in sort-key order.
        _stored(
            ("src", "n", 5, "superseded", ["old"], 0),
            ("src", shadow, 3, "active", ["acme"], 7),
            ("shares-acme", "n", 1, "active", ["acme"], 0),
            ("shares-old", "n", 1, "active", ["old"], 0),
        ),
    )
    entities, hits, source = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    got = await memory_repo.get_by_key(_IDENT, "src", scope=WHOLE_NAMESPACE, ch=ch)
    assert got is not None and (got.namespace, got.label_set_id) == (shadow, 7)
    assert (source["namespace"], source["label_set_id"]) == (got.namespace, got.label_set_id)
    assert entities == ["acme"]
    assert [h["memory_key"] for h in hits] == ["shares-acme"]
