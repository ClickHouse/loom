"""`memory.outline` and `memory.backlinks`: a namespace's table
of contents and a memory's inverse links, read from structure alone."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.api.models_temporal import (
    MemoryBacklinksInput,
    MemoryBacklinksOutput,
    MemoryOutlineInput,
    MemoryOutlineOutput,
)
from server.memory.app import curation as cur
from server.operations.registry import ALL_OPERATIONS
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _RoutedCH:
    """Answers each query by the table it names; records the SQL and params."""

    def __init__(self, by_table: dict[str, list[dict[str, Any]]]) -> None:
        self.by_table = by_table
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        for table, rows in self.by_table.items():
            if table in sql:
                return rows
        return []


@pytest.fixture
def qualified_outline_sources(monkeypatch):
    """Outline formatting receives qualified rows, each with the class the source check
    names (`""` unless the row names one); source proof has separate cases."""

    async def qualified(ch, rows, **kwargs):
        return [{"source_class": "", **r} for r in rows]

    monkeypatch.setattr("server.memory.store.summary_sources.current_summary_sources", qualified)


def test_ops_are_registered_for_viewers_and_classed_as_reads() -> None:
    from server.insights.app.op_mix import classify

    for name, inp, out in (
        ("memory.outline", MemoryOutlineInput, MemoryOutlineOutput),
        ("memory.backlinks", MemoryBacklinksInput, MemoryBacklinksOutput),
    ):
        op = next(o for o in ALL_OPERATIONS if o.name == name)
        assert op.required_role.name == "VIEWER" and op.idempotent
        assert op.input_model is inp and op.output_model is out
        assert classify(name) == "read"


@pytest.mark.asyncio
@pytest.mark.usefixtures("qualified_outline_sources")
async def test_outline_composes_counts_sessions_hubs_communities_and_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _RoutedCH(
        {
            "coalesce(valid_at, created_at)": [
                {
                    "session_id": "ns:s4",
                    "summary_text": "Discussed the parish workshop. Then planned the retreat.",
                    "kf": 3,
                    "df": 7,
                    "d": datetime(2025, 9, 3),
                    "source_class": "external",
                },
                {
                    "session_id": "ns:s2",
                    "summary_text": "Asked about knee strain",
                    "kf": 1,
                    "df": 2,
                    "d": datetime(2025, 9, 1),
                },
            ],
            "count() AS c FROM loom.session_summaries": [{"c": 23}],
            "loom.entity_degree": [
                {"entity": "parish", "degree": 40},
                {"entity": "ottawa", "degree": 12},
            ],
            "loom.entity_communities": [
                {
                    "community_id": 0,
                    "label": "parish",
                    "size": 9,
                    "computed_at": "2026-09-12 18:54:48",
                }
            ],
            "memory_type = 'profile'": [{"chars": 512}],
            "GROUP BY memory_type": [
                {"memory_type": "semantic", "c": 120},
                {"memory_type": "preference", "c": 6},
            ],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_outline(
        MemoryOutlineInput(org="o", namespace="n", agent="a", user_id="u", sessions_limit=1)
    )
    assert out.rows_by_type == {"semantic": 120, "preference": 6}
    assert out.sessions_total == 23 and len(out.sessions) == 1
    s0 = out.sessions[0]
    assert s0.session_id == "ns:s4" and s0.date == "2025-09-03"
    assert s0.headline == "Discussed the parish workshop." and s0.key_facts == 3 and s0.rows == 7
    assert [h.entity for h in out.hubs] == ["parish", "ottawa"]
    assert out.communities[0].label == "parish" and out.communities[0].size == 9
    assert out.profile_chars == 512
    # the session names the class the source check gave its digest
    assert s0.source_class == "external"
    # the digest page asked for one more row than the limit, to know it was cut
    digest_call = next(p for sql, p in ch.calls if "summary_text" in sql)
    assert digest_call["lim"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("explain", [False, True], ids=["lean", "whole"])
async def test_the_outline_s_type_names_are_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch, explain: bool
) -> None:
    """The outline counts its live rows by memory type in a mapping, over rows of every
    class and with no class of them. Over MCP each key a writer chose as a type is fenced
    as data, in the text block and in `structuredContent`, a name shaped like a fence
    marker inside its block; one of Loom's own type names stays the key as written, so a
    reader that looks a count up by that name finds it, and every count is the handler's.
    The handler's answer, which HTTP sends, holds every key as written. Fails when a type
    a writer chose is a key as written over MCP, when one of Loom's own is fenced, or
    when a count changes."""
    from tests.unit.test_untrusted_fence import (
        _MARKED_NAME,
        _OWN_TYPE,
        _WRITER_S_TYPE,
        _count_name,
        _mcp_reply,
    )

    counted = {_WRITER_S_TYPE: 120, _OWN_TYPE: 6, _MARKED_NAME: 2}
    by_type = [{"memory_type": kind, "c": n} for kind, n in counted.items()]
    monkeypatch.setattr(
        "server.core.ch.get_client", lambda: _RoutedCH({"GROUP BY memory_type": by_type})
    )
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert out.rows_by_type == counted

    shown, noted = _mcp_reply(monkeypatch, "memory.outline", out, explain=explain)
    for sent in shown:
        assert sent["rows_by_type"] == {
            _count_name("rows_by_type", kind): n for kind, n in counted.items()
        }
        assert sent["rows_by_type"][_OWN_TYPE] == 6
    assert noted


@pytest.mark.asyncio
async def test_outline_skips_the_profile_read_for_the_dash_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _RoutedCH({})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert out.profile_chars == 0 and out.sessions == [] and out.rows_by_type == {}
    assert not any("memory_type = 'profile'" in sql for sql, _ in ch.calls)


async def test_outline_withholds_a_legacy_digest_without_source_proof(monkeypatch):
    ch = _RoutedCH(
        {"coalesce(valid_at, created_at)": [{"session_id": "s", "summary_text": "An old claim"}]}
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert out.sessions == []


def test_headline_takes_the_first_sentence_or_clips() -> None:
    assert cur._headline("One. Two.") == "One."
    assert cur._headline("x" * 300) == "x" * 160
    assert cur._headline("  many   spaces here  ") == "many spaces here"


@pytest.fixture
def link_ends_asked(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """`unserved_ends` that serves every end, with what each call asked."""
    asked: list[set[str]] = []

    async def unserved(org: str, namespace: str, keys: Any) -> set[str]:
        assert (org, namespace) == ("o", "n")
        asked.append(set(keys))
        return set()

    monkeypatch.setattr(cur, "unserved_ends", unserved)
    return asked


@pytest.mark.asyncio
@pytest.mark.usefixtures("qualified_outline_sources")
async def test_backlinks_reads_the_six_inverse_sources(
    monkeypatch: pytest.MonkeyPatch, link_ends_asked: list[set[str]]
) -> None:
    ch = _RoutedCH(
        {
            # first: the classes read reads the version history too
            "memory_key IN {keys:Array(String)}": [
                {"memory_key": "user_parish_role", "classes": ["asserted", "external"]},
                {"memory_key": "user_retreat", "classes": ["asserted", "derived"]},
            ],
            # before the versions: the count reads the ids of the versions it may count
            "loom.memory_belief_sources": [{"c": 4}],
            "loom.memory_versions": [
                {"version": 3, "status": "active", "created_at": "2026-09-13 08:00:00"},
                {"version": 2, "status": "superseded", "created_at": "2026-09-12 08:00:00"},
            ],
            "has(derived_from, {k:String})": [{"session_id": "ns:s3", "d": "2025-09-03 00:00:00"}],
            "AND to_key = {key:String}": [
                {
                    "memory_key": "user_new_pref",
                    "relation": "supersedes",
                    "created_at": "2026-09-13",
                }
            ],
            "AND from_key = {key:String}": [
                {
                    "memory_key": "user_old_pref",
                    "relation": "derived_from",
                    "created_at": "2026-09-12",
                }
            ],
            "loom.entity_edge_memories": [
                {"memory_key": "user_parish_role", "shared": ["parish", "ottawa"]},
                {"memory_key": "user_retreat", "shared": ["parish"]},
                {"memory_key": "user_gone", "shared": ["ottawa"]},
            ],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="user_pref", limit=5)
    )
    assert out.found and [v.version for v in out.versions] == [3, 2]
    assert out.digests[0].session_id == "ns:s3" and out.digests[0].date == "2025-09-03"
    assert (
        out.links_in[0].memory_key == "user_new_pref" and out.links_in[0].relation == "supersedes"
    )
    assert out.links_out[0].relation == "derived_from"
    # The key is checked first, then the other end of each list's links.
    assert link_ends_asked[0] == {"user_pref"}
    assert sorted(map(sorted, link_ends_asked[1:])) == [["user_new_pref"], ["user_old_pref"]]
    assert out.evidence_count == 4
    assert out.related[0].shared_entities == ["parish", "ottawa"]
    # each related key names the strictest class of its rows, one with no row reads as copied
    assert [r.source_class for r in out.related] == ["external", "", "imported"]
    [(keys_sql, keys_params)] = [(sql, p) for sql, p in ch.calls if "{keys:" in sql]
    assert keys_params["keys"] == ["user_gone", "user_parish_role", "user_retreat"]
    # the caller's org and namespace bind the read, as every other read of the answer
    assert (keys_params["org"], keys_params["ns"]) == ("o", "n")
    assert "org = {org:String} AND namespace = {ns:String}" in keys_sql
    # every version of the key, a replaced one too: the history, with no `FINAL`
    assert "FROM loom.memory_versions" in keys_sql and "FINAL" not in keys_sql
    assert all("user_pref" in (p.get("k"), p.get("key")) for sql, p in ch.calls if sql != keys_sql)
    # The link tables are ReplacingMergeTree(created_at): a tombstoned link is a
    # newer version of the same key, so the reads take the latest version only.
    edge_sql = [sql for sql, _ in ch.calls if "loom.operator_edges" in sql]
    assert len(edge_sql) == 2 and all("loom.operator_edges FINAL" in sql for sql in edge_sql)
    [ev_sql] = [sql for sql, _ in ch.calls if "loom.memory_belief_sources" in sql]
    assert "argMax(tombstoned_at, created_at)" in ev_sql and "HAVING tomb_latest IS NULL" in ev_sql


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.usefixtures("link_ends_asked")
async def test_the_evidence_count_takes_the_sources_of_the_versions_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled row of the key is stored in the target's derived shadow, and its belief
    sources beside it: the count takes those of a row whose label set the caller reads, and
    none of a row of a set it does not, though both hold the key."""
    shadow = "n~derived"
    a, b, c = (str(uuid.UUID(int=n)) for n in (1, 2, 3))

    def version(ns: str, agent: str, mid: str, label: int) -> str:
        return f"('o', '{ns}', '{agent}', '-', '-', 'k', 1, '{mid}', {label}, '2026-01-05')"

    def source(ns: str, mid: str, n: int) -> str:
        return f"('o', '{ns}', 'k', '{mid}', '{uuid.UUID(int=100 + n)}', '2026-01-05')"

    local = LocalCH(
        "USE loom",
        ddl("memory_versions"),
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, version, memory_id, label_set_id, created_at) VALUES "
        + ", ".join(
            [version("n", "a", a, 0), version(shadow, "b", b, 7), version(shadow, "c", c, 8)]
        ),
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id, "
        "evidence_id, created_at) VALUES "
        + ", ".join([source("n", a, 1), source(shadow, b, 2), source(shadow, c, 3)]),
    )
    routed = _RoutedCH({})

    class _CH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            if "loom.memory_belief_sources" in sql:
                return list(await local.query_all(sql, params))
            return await routed.query_all(sql, params)

    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()), shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k", limit=5)
    )
    assert out.evidence_count == 2


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.usefixtures("link_ends_asked")
async def test_the_evidence_count_judges_each_sources_newest_link_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link's newest version says which memory it names: a source first linked to a row
    the caller reads and then to one it does not is not counted, and a source linked under
    both the target and its shadow is counted once."""
    shadow = "n~derived"
    a, b, c = (str(uuid.UUID(int=n)) for n in (1, 2, 3))

    def version(ns: str, agent: str, mid: str, label: int) -> str:
        return f"('o', '{ns}', '{agent}', '-', '-', 'k', 1, '{mid}', {label}, '2026-01-05')"

    def source(ns: str, mid: str, n: int, day: int = 5) -> str:
        return f"('o', '{ns}', 'k', '{mid}', '{uuid.UUID(int=100 + n)}', '2026-01-0{day}')"

    links = (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id, "
        "evidence_id, created_at) VALUES "
    )
    local = LocalCH(
        "USE loom",
        ddl("memory_versions"),
        ddl("memory_belief_sources"),
        # Each link version stays in the part it was written to, as before a merge.
        "SYSTEM STOP MERGES loom.memory_belief_sources",
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, version, memory_id, label_set_id, created_at) VALUES "
        + ", ".join(
            [version("n", "a", a, 0), version(shadow, "b", b, 7), version(shadow, "c", c, 8)]
        ),
        links
        + ", ".join(
            [
                source("n", a, 1),
                source(shadow, b, 2),
                source(shadow, c, 3),
                source(shadow, b, 4),
                source("n", a, 5),
                source(shadow, b, 5),
            ]
        ),
        links + source(shadow, c, 4, day=6),
    )
    routed = _RoutedCH({})

    class _CH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            if "loom.memory_belief_sources" in sql:
                return list(await local.query_all(sql, params))
            return await routed.query_all(sql, params)

    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()), shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k", limit=5)
    )
    assert out.evidence_count == 3  # sources 101, 102 and 105


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_key_names_the_class_of_a_version_a_revision_in_loom_replaced() -> None:
    """An imported version that a write in Loom replaced at the same identity lent the
    graph its names, which the graph keeps once `loom.memory` merges the identity into its
    newest version: the classes come from the version history, which keeps every version,
    so the key still names `imported`. Another identity's copied version counts too, and
    another namespace's does not."""

    def version(key: str, v: int, cls: str, agent: str = "a", ns: str = "n") -> str:
        return f"('o', '{ns}', '{agent}', 'u', '-', '{key}', {v}, '{cls}', '2026-01-05')"

    cols = "org, namespace, agent, user_id, session_id, memory_key, version, source_class"
    rows = ", ".join(
        [
            version("k1", 1, "imported"),
            version("k1", 2, "asserted"),
            version("k2", 1, "asserted"),
            version("k2", 1, "imported", ns="other"),
            version("k3", 1, "external", agent="b"),
            version("k3", 1, "asserted"),
        ]
    )
    ch = LocalCH(
        "USE loom",
        ddl("memory"),
        ddl("memory_versions"),
        f"INSERT INTO loom.memory ({cols}, created_at) VALUES {rows}",
        f"INSERT INTO loom.memory_versions ({cols}, created_at) VALUES {rows}",
        "OPTIMIZE TABLE loom.memory FINAL",
    )
    got = await cur._key_classes(ch, "o", "n", ["k1", "k2", "k3", "gone"])
    assert got == {"k1": "imported", "k2": "", "k3": "external"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("link_ends_asked")
async def test_the_classes_of_many_long_keys_are_read_a_form_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keys a backlink lists can pass one form field's bytes (`ch_params.FIELD_BYTES`)
    together: the classes are read a field's worth at a time and merged."""
    from server.core import ch_params

    keys = [f"k{i:03}-" + "x" * 1000 for i in range(200)]
    ch = _RoutedCH(
        {
            "loom.entity_edge_memories": [{"memory_key": k, "shared": ["parish"]} for k in keys],
        }
    )
    read: list[list[str]] = []

    async def query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "{keys:" not in sql:
            return await _RoutedCH.query_all(ch, sql, params)
        part = list((params or {})["keys"])
        read.append(part)
        return [{"memory_key": k, "classes": ["external"]} for k in part]

    monkeypatch.setattr(ch, "query_all", query_all)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k", limit=200)
    )
    assert len(read) > 1 and [k for part in read for k in part] == sorted(keys)
    assert all(ch_params.rendered_width(part) <= ch_params.FIELD_BYTES for part in read)
    assert {r.source_class for r in out.related} == {"external"} and len(out.related) == 200


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_outline_session_names_the_class_of_the_memories_its_digest_repeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outline reads its sessions through the digest source check, which names the
    class of the memories each digest repeats: copied when one is, or names none."""
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_verify import _row

    classes = {"s0": "external", "s1": "asserted", "s2": ""}
    rows = [
        {
            "session_id": session,
            "agent": "a",
            "user_id": "-",
            "summary_text": f"digest {session}",
            "key_facts": [f"digest {session}"],
            "derived_from": ["k1"],
            "created_at": datetime(2026, 9, 12),
            "d": datetime(2026, 9, 12),
        }
        for session in classes
    ]
    heads = [
        _row(
            namespace="n",
            agent="a",
            session_id=session,
            memory_key="k1",
            value=f"digest {session}",
            source_class=cls,
        )
        for session, cls in classes.items()
    ]

    async def read(keys, **kwargs):
        return {identity_key(r): r for r in heads if identity_key(r) in keys}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
    monkeypatch.setattr(
        "server.core.ch.get_client", lambda: _RoutedCH({"coalesce(valid_at, created_at)": rows})
    )
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert [(s.session_id, s.source_class) for s in out.sessions] == [
        ("s0", "external"),
        ("s1", ""),
        ("s2", "imported"),
    ]


@pytest.fixture
def lapsed_digests(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], list[Any]]:
    """Two digests of `k1`, of sessions s0 and s1, each repeating its own head of the key,
    under a label scope that does not hold the removal s1's head carries: the digest rows
    and the heads, which a case may replace."""
    from server.core import label_scope
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_verify import _row

    lapsed = "ops#1:public"
    rows: list[dict[str, Any]] = []
    heads: list[Any] = []
    for session, removed in (("s0", []), ("s1", [lapsed])):
        text = f"digest {session}"
        at = datetime(2026, 9, 12)
        rows.append(
            {
                "session_id": session,
                "agent": "a",
                "user_id": "-",
                "summary_text": text,
                "key_facts": [text],
                "derived_from": ["k1"],
                "created_at": at,
                "d": at,
            }
        )
        heads.append(
            _row(
                namespace="n",
                agent="a",
                session_id=session,
                memory_key="k1",
                value=text,
                reach_removed=removed,
            )
        )

    async def read(keys, **kwargs):
        return {identity_key(r): r for r in heads if identity_key(r) in keys}

    async def scope_of(_org: str, _targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("n",), unheld={"n": (lapsed,)})

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    return rows, heads


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_outline_lists_no_session_whose_digest_repeats_a_memory_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, lapsed_digests: tuple[list[dict[str, Any]], list[Any]]
) -> None:
    """A digest repeats its memories word for word: the outline leaves out the session of
    one that repeats a memory carrying a removal the caller does not hold, and its total
    counts the digests that caller reads, not every live one."""
    rows, heads = lapsed_digests
    ch = _RoutedCH(
        {
            "coalesce(valid_at, created_at)": rows,
            "count() AS c FROM loom.session_summaries": [{"c": len(rows)}],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert [s.session_id for s in out.sessions] == ["s0"]
    assert out.sessions_total == 1
    assert not any("count() AS c FROM loom.session_summaries" in sql for sql, _ in ch.calls)
    # With both read, past `sessions_limit` the total counts one more than the page.
    heads[1] = heads[1].model_copy(update={"reach_removed": []})
    out = await cur.handle_memory_outline(
        MemoryOutlineInput(org="o", namespace="n", agent="a", sessions_limit=1)
    )
    assert [s.session_id for s in out.sessions] == ["s0"] and out.sessions_total == 2


@pytest.mark.asyncio
async def test_backlinks_list_a_link_only_beside_the_items_at_both_its_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a link is listed by namespace name alone: the key at its other end, a row
    the caller does not read or a session whose digest it is not served, would be named. A
    key the caller is not served answers as one nothing names, whatever links it has: its
    dependents and evidence counted would tell of it."""
    unserved: set[str] = set()
    asked: list[set[str]] = []

    async def unserved_ends(org: str, namespace: str, keys: Any) -> set[str]:
        asked.append(set(keys))
        return unserved & set(keys)

    async def dependents_total(*_a: Any, **_k: Any) -> int:
        return 3

    def link(key: str) -> dict[str, Any]:
        return {"memory_key": key, "relation": "supports", "created_at": "2026-09-13"}

    ch = _RoutedCH(
        {
            "AND to_key = {key:String}": [link("secret"), link("plan")],
            "AND from_key = {key:String}": [link("summary:s9"), link("notes")],
            "loom.memory_belief_sources": [{"c": 2}],
            "loom.memory_versions": [{"version": 1, "status": "active"}],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cur, "unserved_ends", unserved_ends)
    monkeypatch.setattr(cur, "dependents_total", dependents_total)
    inp = MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="user_pref")
    unserved.update({"secret", "summary:s9"})
    out = await cur.handle_memory_backlinks(inp)
    assert [e.memory_key for e in out.links_in] == ["plan"]
    assert [e.memory_key for e in out.links_out] == ["notes"]
    assert (out.found, out.dependents_total, out.evidence_count) == (True, 3, 2)
    # A key whose rows the caller does not read answers as a key nothing names, whatever
    # links it has: it is checked first, and nothing is read past that check.
    unserved.add("user_pref")
    ch.calls.clear()
    asked.clear()
    assert await cur.handle_memory_backlinks(inp) == MemoryBacklinksOutput(memory_key="user_pref")
    assert ch.calls == [] and asked == [{"user_pref"}]


async def test_backlinks_read_on_past_the_links_they_leave_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list of links is cut at `limit` before the links left out are dropped:
    a reader whose label scope hides the newest links of a key would get fewer than
    `limit`, or none, though it reads older ones, and the length of a list would count the
    hidden links among the newest."""
    from server.memory.store import operator_edges

    def link(key: str, day: int) -> dict[str, Any]:
        at = f"2026-09-{day:02} 08:00:00"
        return {"memory_key": key, "relation": "supports", "created_at": at}

    # Newest first, as `key_links` answers.
    stored = {
        "in": [link("secret1", 14), link("secret2", 13), link("secret3", 12), link("plan", 11)]
        + [link("older", 10)],
        "out": [link("secret4", 14), link("notes", 9)],
    }
    reads: list[tuple[str, Any, int]] = []

    async def key_links(
        _org: str, _ns: str, key: str, *, direction: str, limit: int, after: Any, ch: Any
    ) -> list[dict[str, Any]]:
        assert key == "k"
        reads.append((direction, after, limit))
        return [r for r in stored[direction] if after is None or cur._link_at(r) < after][:limit]

    async def unserved_ends(_org: str, _ns: str, keys: Any) -> set[str]:
        return {k for k in keys if k.startswith("secret")}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _RoutedCH({}))
    monkeypatch.setattr(operator_edges, "key_links", key_links)
    monkeypatch.setattr(cur, "unserved_ends", unserved_ends)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k", limit=1)
    )
    assert [e.memory_key for e in out.links_in] == ["plan"]
    assert [e.memory_key for e in out.links_out] == ["notes"]
    # Each list reads one past its limit, then on from the last link it read, twice as
    # many, until it holds one past its limit or its links end.
    assert sorted(reads, key=lambda r: r[0]) == [
        ("in", None, 2),
        ("in", ("2026-09-13 08:00:00", "secret2", "supports"), 4),
        ("out", None, 2),
        ("out", ("2026-09-09 08:00:00", "notes", "supports"), 4),
    ]


async def test_backlinks_refuse_a_request_bound_below_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when backlinks reach a request bound to one user: none of its reads keeps the
    answer inside that scope, so the handler refuses it, as the transports do first."""
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import ReadFilters, read_filters_bound

    def no_client() -> Any:
        raise AssertionError("read under a narrowed scope")

    monkeypatch.setattr("server.core.ch.get_client", no_client)
    one_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    with read_filters_bound(None, one_user), pytest.raises(AuthInsufficientError):
        await cur.handle_memory_backlinks(
            MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k")
        )


@pytest.mark.usefixtures("no_blacklisted_values", "link_ends_asked")
async def test_backlinks_list_no_digest_that_repeats_a_memory_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, lapsed_digests: tuple[list[dict[str, Any]], list[Any]]
) -> None:
    """Fails when a digest is listed by its lineage alone: the session of one that repeats
    a memory carrying a removal the caller does not hold would be named, as `memory.digests`
    does not name it."""
    rows, _ = lapsed_digests
    ch = _RoutedCH({"coalesce(valid_at, created_at)": rows})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k1")
    )
    assert [(d.session_id, d.date) for d in out.digests] == [("s0", "2026-09-12")]
    [(sql, params)] = [(sql, p) for sql, p in ch.calls if "coalesce(valid_at, created_at)" in sql]
    assert "has(derived_from, {k:String})" in sql and params["k"] == "k1"


@pytest.mark.asyncio
async def test_backlinks_of_an_unknown_key_is_empty_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _RoutedCH({})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="nope")
    )
    assert not out.found and out.evidence_count == 0 and out.related == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("link_ends_asked")
async def test_backlinks_of_a_decision_key_list_its_resting_documents_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app.resting_documents import RestingDocuments
    from server.memory.api.models_decision import RestingDocumentOut
    from server.memory.domain.decision_scope import decision_key
    from server.observability import degradations

    doc = RestingDocumentOut(namespace="docs", source_uri="runbook.md", title="Rollback runbook")
    asked: list[tuple[list[str], int]] = []

    async def resting(org, ns, keys, *, cap):
        asked.append((list(keys), cap))
        return RestingDocuments([doc], 3)

    ch = _RoutedCH({"loom.memory_versions": [{"version": 1, "status": "active"}]})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cur, "resting_documents", resting)
    key = decision_key("deploy", "Roll back or hotfix the image?")
    inp = MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key=key, limit=5)
    out = await cur.handle_memory_backlinks(inp)
    assert asked == [([key], 5)]
    assert out.resting_documents == [doc] and out.resting_documents_total == 3

    async def unread(org, ns, keys, *, cap):
        raise TimeoutError("the link table did not answer")

    monkeypatch.setattr(cur, "resting_documents", unread)
    degradations.begin()
    out = await cur.handle_memory_backlinks(inp)
    assert out.found and out.resting_documents == [] and out.resting_documents_total == 0
    assert degradations.current() == ["memory.backlinks: resting_documents_unread (TimeoutError)"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("qualified_outline_sources")
async def test_outline_shows_no_headline_for_a_digest_that_reads_as_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit._fake_credentials import OPENAI_KEY

    ch = _RoutedCH(
        {
            "coalesce(valid_at, created_at)": [
                {"session_id": "ns:s1", "summary_text": f"Key {OPENAI_KEY}. Then lunch."},
                {"session_id": "ns:s2", "summary_text": "Planned the retreat."},
            ],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await cur.handle_memory_outline(MemoryOutlineInput(org="o", namespace="n", agent="a"))
    assert [s.headline for s in out.sessions] == ["", "Planned the retreat."]
