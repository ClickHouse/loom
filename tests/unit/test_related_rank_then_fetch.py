"""Memory.related ranks on the columns that rank.

A candidate scan that read `substring(value, 1, 1200)` for every row sharing
an entity with the source would read tens of MB to return four hits. It reads
the key columns and `entities` only, keeps
the top_k, and fetches the winners' excerpts from the stored 2 KB preview
by their exact `(memory_id, version)` without FINAL.
"""

from __future__ import annotations

import functools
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
    """The source read hides expired rows and orders as a keyed read does. A guard for a
    machine without the clickhouse binary, where the cases that run the read
    (`test_the_source_read_picks_the_row_memory_get_answers` and
    `test_an_expired_target_head_leaves_the_source_to_its_shadow_row`) skip."""
    ch: Any = _CH()  # answers the reads the statements make
    await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    source = " ".join(ch.sqls[0].split())
    assert "AND (expires_at IS NULL OR expires_at > now())" in source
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


def _stored(*rows: tuple[str, str, int, str, list[str], int, str]) -> str:
    """One insert of `rows`, each (key, namespace, version, status, entities, label set,
    expires_at as SQL)."""
    values = ", ".join(
        f"('o', '{ns}', 'a', '-', '-', '{key}', '0000000{i}-0000-0000-0000-000000000000',"
        f" 'semantic', '{key}', {version}, '{status}', {entities!r}, {set_id}, {expires})"
        for i, (key, ns, version, status, entities, set_id, expires) in enumerate(rows, 1)
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, entities, label_set_id, expires_at)"
        f" VALUES {values}"
    )


_SHADOW = shadow_of("n")
# Past on any day the test runs.
_EXPIRED = "toDateTime('2001-01-01 00:00:00')"


@pytest.fixture
def shadow_set_7(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader whose scope of `n` reads its shadow's rows of the set 7."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={_SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)


async def _source_and_get(ch: Any) -> tuple[list[str], list[dict[str, Any]], Any, Any]:
    """The related read of `src` and what `memory.get`'s read, which hides expired rows,
    answers for that key."""
    entities, hits, source = await memory_repo.find_related_by_entities(
        _IDENT, "src", top_k=5, min_overlap=1, ch=ch, scope=WHOLE_NAMESPACE
    )
    got = await memory_repo.get_by_key(
        _IDENT, "src", scope=WHOLE_NAMESPACE, ch=ch, include_expired=False
    )
    return entities, hits, source, got


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_source_read_picks_the_row_memory_get_answers(shadow_set_7: None) -> None:
    """The target and its shadow both hold the source's key: the read takes the row
    `memory.get` answers, a served row before any other, then the newest. A read that
    leaves the pick to the order rows come in takes the target's superseded row and fails
    on `('n', 0) != ('n~derived', 7)`."""
    ch: Any = LocalCH(
        ddl("memory"),
        # One key superseded in the target at the higher version and active in its shadow,
        # in one part, where the target's row comes first in sort-key order.
        _stored(
            ("src", "n", 5, "superseded", ["old"], 0, "NULL"),
            ("src", _SHADOW, 3, "active", ["acme"], 7, "NULL"),
            ("shares-acme", "n", 1, "active", ["acme"], 0, "NULL"),
            ("shares-old", "n", 1, "active", ["old"], 0, "NULL"),
        ),
    )
    entities, hits, source, got = await _source_and_get(ch)
    assert got is not None and (got.namespace, got.label_set_id) == (_SHADOW, 7)
    assert (source["namespace"], source["label_set_id"]) == (got.namespace, got.label_set_id)
    assert entities == ["acme"]
    assert [h["memory_key"] for h in hits] == ["shares-acme"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_an_expired_target_head_leaves_the_source_to_its_shadow_row(
    shadow_set_7: None,
) -> None:
    """An active target head past its `expires_at`, at the higher version, beside an
    unexpired shadow row of the key: `memory.get` answers the shadow row, and so does the
    source read. A read that keeps expired rows takes the target's and fails on
    `('n', 0) != ('n~derived', 7)`. With the shadow row gone too, the key answers as
    missing."""
    ch: Any = LocalCH(
        ddl("memory"),
        _stored(
            ("src", "n", 5, "active", ["old"], 0, _EXPIRED),
            ("src", _SHADOW, 3, "active", ["acme"], 7, "NULL"),
            ("shares-acme", "n", 1, "active", ["acme"], 0, "NULL"),
        ),
    )
    entities, hits, source, got = await _source_and_get(ch)
    assert got is not None and (got.namespace, got.label_set_id) == (_SHADOW, 7)
    assert (source["namespace"], source["label_set_id"]) == (got.namespace, got.label_set_id)
    assert entities == ["acme"]
    assert [h["memory_key"] for h in hits] == ["shares-acme"]
    alone: Any = LocalCH(ddl("memory"), _stored(("src", "n", 5, "active", ["old"], 0, _EXPIRED)))
    assert await _source_and_get(alone) == ([], [], {}, None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_source_past_its_expiry_answers_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source read leaves out an expired row, and so does the probe that tells a
    missing source from one without entities. A probe that keeps expired rows fails on
    `'source_has_no_entities' == 'source_not_found'`."""
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app.dedup import handle_memory_related

    ch: Any = LocalCH(ddl("memory"), _stored(("src", "n", 5, "active", ["old"], 0, _EXPIRED)))
    find, get = memory_repo.find_related_by_entities, memory_repo.get_by_key
    monkeypatch.setattr(memory_repo, "find_related_by_entities", functools.partial(find, ch=ch))
    monkeypatch.setattr(memory_repo, "get_by_key", functools.partial(get, ch=ch))
    out = await handle_memory_related(
        MemoryRelatedInput(org="o", namespace="n", agent="a", memory_key="src")
    )
    assert (out.results, out.source_entities, out.reason) == ([], [], "source_not_found")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_source_the_caller_reads_through_an_own_only_set_is_the_row_memory_get_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller reads the shadow's set 8 only on the rows it wrote (`own_only`): the
    key's newer shadow row, which it wrote, is what `memory.get` answers, and so is the
    source. A source read whose label condition names no table leaves own-only sets out
    and fails on `('n', 0) != ('n~derived', 8)`."""
    ana = "human:ana"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, own_only={_SHADOW: frozenset({8})}, own_actor=ana)

    monkeypatch.setattr(label_scope, "_loader", load)
    ch: Any = LocalCH(
        ddl("memory"),
        _stored(("src", "n", 3, "active", ["old"], 0, "NULL")),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, entities, label_set_id, actor)"
        f" VALUES ('o', '{_SHADOW}', 'a', '-', '-', 'src',"
        f" '00000002-0000-0000-0000-000000000000', 'semantic', 'src', 5, 'active', ['acme'],"
        f" 8, '{ana}')",
    )
    entities, _hits, source, got = await _source_and_get(ch)
    assert got is not None and (got.namespace, got.label_set_id) == (_SHADOW, 8)
    assert (source["namespace"], source["label_set_id"]) == (got.namespace, got.label_set_id)
    assert entities == ["acme"]


def _decision(version: int, set_id: int, verified_by: str) -> str:
    """A version of the decision `d1` in `n`'s shadow, sharing `acme` with `src`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, entities, label_set_id,"
        f" verified_by) VALUES ('o', '{_SHADOW}', 'a', '-', '-', 'd1',"
        f" '00000009-0000-0000-0000-000000000000', 'decision', 'd1', {version}, 'active',"
        f" ['acme'], {set_id}, '{verified_by}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_decision_written_since_the_scan_under_an_unread_set_lends_no_trust(
    monkeypatch: pytest.MonkeyPatch, shadow_set_7: None
) -> None:
    """memory.related reads a matched decision's head for its trust fields after the scan.
    A version written between the two under a label set the request does not read is the
    key's head then: it is not read, and the decision is served without trust fields. A
    head read with no label condition passes that version on and fails on
    `[('d1', 2, 'human:other')] == []`."""
    from server.memory.api.models_graph import MemoryRelatedInput
    from server.memory.app import decision_trust
    from server.memory.app.dedup import handle_memory_related
    from server.memory.store import reads

    ch: Any = LocalCH(
        ddl("memory"),
        _stored(("src", "n", 1, "active", ["acme"], 0, "NULL")),
        _decision(1, 7, ""),
    )
    find = memory_repo.find_related_by_entities
    written: list[str] = []

    async def scan_then_write(*args: Any, **kwargs: Any) -> Any:
        kwargs.pop("groups", None)
        found = await find(*args, **kwargs, ch=ch)
        ch.setup += written
        return found

    trusted: list[tuple[str, int, str]] = []

    async def apply_page_trust(org: str, rows: Any, **_: Any) -> None:
        trusted.extend((r["memory_key"], int(r["version"]), r["verified_by"]) for _m, r in rows)

    monkeypatch.setattr(memory_repo, "find_related_by_entities", scan_then_write)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(decision_trust, "apply_page_trust", apply_page_trust)
    asked = MemoryRelatedInput(org="o", namespace="n", agent="a", memory_key="src")
    out = await handle_memory_related(asked)
    # The head read under the request's scope finds the version the scan served.
    assert [h.memory_key for h in out.results] == ["d1"]
    assert trusted == [("d1", 1, "")]
    trusted.clear()
    written.append(_decision(2, 9, "human:other"))
    out = await handle_memory_related(asked)
    assert [h.memory_key for h in out.results] == ["d1"]
    assert trusted == []


@pytest.mark.asyncio
async def test_the_postgres_head_read_takes_the_request_s_scope(
    monkeypatch: pytest.MonkeyPatch, shadow_set_7: None
) -> None:
    """Under the Postgres authority the head read for trust fields adds the request's
    condition, over the target of the key's shadow, after the six key arrays; the parked
    search page's head read (`judged_heads`) adds nothing."""
    from server.core import pg
    from server.memory.store import reads

    sent: list[tuple[str, list[Any]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, list(args)))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    key = ("o", _SHADOW, "a", "-", "-", "d1")
    scope = LabelScope(targets=("n",), shadows={_SHADOW: (7,)})
    assert await reads.guidance_heads([key]) == {}
    assert await reads.judged_heads([key]) == {}
    (scoped, scoped_args), (plain, plain_args) = sent
    arrays: list[Any] = [[part] for part in key]
    bound = list(arrays)
    where = label_scope.pg_namespaces(
        scope, label_scope.binder(bound), alias="c", table="loom.memory"
    )
    assert "label_set_id" in where
    assert (scoped, scoped_args) == (f"{plain}WHERE {where}", bound)
    assert plain_args == arrays
