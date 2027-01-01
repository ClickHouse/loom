"""`memory.outline` and `memory.backlinks`: a namespace's table
of contents and a memory's inverse links, read from structure alone."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.memory.api.models_temporal import (
    MemoryBacklinksInput,
    MemoryBacklinksOutput,
    MemoryOutlineInput,
    MemoryOutlineOutput,
)
from server.memory.app import curation as cur
from server.memory.domain.decision_scope import decision_key
from server.memory.domain.summary_provenance import render_summary
from server.operations.registry import ALL_OPERATIONS
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _RoutedCH:
    """Answers each query by the table it names; records the SQL and params."""

    def __init__(self, by_table: dict[str, list[dict[str, Any]]]) -> None:
        self.by_table = by_table
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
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
            "loom.memory_belief_sources": [{"n": 4}],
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
    # The evidence count is one read, which judges each link by its latest row.
    [ev_sql] = [sql for sql, _ in ch.calls if "loom.memory_belief_sources" in sql]
    assert "LIMIT 1 BY" in ev_sql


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
    the caller does not read or a session whose digest it is not served, would be named."""
    unserved: set[str] = set()

    async def unserved_ends(org: str, namespace: str, keys: Any) -> set[str]:
        return unserved & set(keys)

    async def dependents_total(*_a: Any, **_k: Any) -> int:
        return 3

    def link(key: str) -> dict[str, Any]:
        return {"memory_key": key, "relation": "supports", "created_at": "2026-09-13"}

    ch = _RoutedCH(
        {
            "AND to_key = {key:String}": [link("secret"), link("plan")],
            "AND from_key = {key:String}": [link("summary:s9"), link("notes")],
            "loom.memory_versions": [{"version": 1, "status": "active"}],
            "loom.memory_belief_sources": [{"n": 2}],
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


# A decision key, so the answer reads the documents resting on it too; the label set of the
# shadow the caller reads, and another it does not.
_DECISION = decision_key("deploy", "Roll back or hotfix the image?")
_READ_SET, _UNREAD_SET = 7, 8


class _World:
    """A store that answers each statement by the first of `found` whose marker its SQL
    holds, or with no row, and folds each statement's summary into the request as the
    server's client folds it, its rows read growing with the rows it finds: the
    statements sent, with their parameters."""

    def __init__(self, found: dict[str, list[dict[str, Any]]]) -> None:
        self.found = found
        self.sent: list[tuple[str, str]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        from server.core import request_work

        rows = next((rows for marker, rows in self.found.items() if marker in sql), [])
        self.sent.append((sql, repr(sorted((params or {}).items()))))
        read = 1000 + 100 * len(rows)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000 * (1 + len(rows))}
        )
        return [dict(r) for r in rows]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


def _link(key: str) -> dict[str, Any]:
    return {"memory_key": key, "relation": "supports", "created_at": "2026-09-13 08:00:00"}


# A fact the digest of a session repeats from the key.
_FACT = "Roll back first, then hotfix."
# Every read of the answer finds something at the key: its row, labelled in the shadow
# under a set the caller does not read (the key check's read of its label columns), its
# links both ways, its versions, a complete digest of it, whose sources a digest read goes
# on to, its evidence, a memory sharing an entity with it, a counted dependent, whose
# source's versions the count goes on to, and a document resting on it.
_HIDDEN_ONLY = {
    "max(tombstoned_at) AS deleted_at": [
        {
            "memory_key": _DECISION,
            "namespace": "n~derived",
            "label_set_id": _UNREAD_SET,
            "reach_removed": [],
            "input_namespaces": [],
            "row_actor": "",
            "newest": 1,
            "deleted_at": None,
        }
    ],
    "AND to_key = {key:String}": [_link("plan")],
    "AND from_key = {key:String}": [_link("notes")],
    "ORDER BY version DESC": [
        {"version": 1, "status": "active", "created_at": "2026-09-13 08:00:00"}
    ],
    "has(derived_from, {k:String})": [
        {
            "agent": "a",
            "user_id": "u",
            "session_id": "s3",
            "embedding_model": "e",
            "summary_text": render_summary([_FACT]),
            "key_facts": [_FACT],
            "derived_from": [_DECISION],
            "valid_at": None,
            "created_at": "2026-09-13 08:00:00",
            "version": 1,
            "kf": 1,
            "df": 1,
            "d": "2026-09-13 08:00:00",
        }
    ],
    "loom.memory_belief_sources": [{"n": 2}],
    "loom.entity_edge_memories": [{"memory_key": "plan", "shared": ["parish"]}],
    "to_key IN {keys:Array(String)}": [
        {
            "from_key": "plan",
            "to_key": _DECISION,
            "relation": "depends_on",
            "created_at": "2026-09-13 08:00:00",
            "author": "human:a@x.io",
            "run_id": "",
            "tombstoned_at": None,
            "declared_at": None,
        }
    ],
    "kind = 'rests_on'": [{"namespace": "docs", "source_uri": "runbook.md"}],
}


# The reads each form sends for the key, the key check first.
_READS = {
    False: list(_HIDDEN_ONLY),
    True: ["max(tombstoned_at) AS deleted_at", "to_key IN {keys:Array(String)}"],
}


@pytest.mark.upstream_edges
@pytest.mark.parametrize("dependents_only", [False, True], ids=["whole", "dependents_only"])
async def test_a_key_held_only_by_rows_the_caller_cannot_read_reads_as_a_key_nothing_names(
    monkeypatch: pytest.MonkeyPatch, dependents_only: bool
) -> None:
    """A key whose only row sits in the derived shadow under a set the caller does not
    read, with links, versions, a complete digest, evidence, a memory sharing an entity, a
    counted dependent and a resting document, and a key nothing names: the same answer,
    nothing found or counted, the same statements with the same parameters, the same
    `Server-Timing` and the same ledger row, for the whole answer and for
    `dependents_only`. Fails when the whole answer stops after the key check for the first
    key, one statement where the second sends nine, so the count and the time of its
    statements tell the caller that rows it cannot read hold the key; and when any read goes
    on from what it found at the first, such as a digest's sources or, for the count, the
    versions at its dependent's key."""
    from server.core import label_scope, request_work
    from server.core.event_source import STORE_PARTS_WITHHELD
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    async def scope(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={"n~derived": (_READ_SET,)})

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", scope)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    inp = MemoryBacklinksInput(
        org="o", namespace="n", agent="a", memory_key=_DECISION, dependents_only=dependents_only
    )

    async def read(world: _World) -> tuple[MemoryBacklinksOutput, str, dict[str, str]]:
        monkeypatch.setattr("server.core.ch.get_client", lambda: world)
        with request_work.http_owner({}):
            work = request_work.begin()
            out = await cur.handle_memory_backlinks(inp)
            return out, server_timing_header(1, narrowed=False), request_work_columns(work)

    hidden, absent = _World(_HIDDEN_ONLY), _World({})
    nothing = (MemoryBacklinksOutput(memory_key=_DECISION), "app;dur=1")
    assert await read(hidden) == await read(absent) == (*nothing, {STORE_PARTS_WITHHELD: "true"})
    assert len(hidden.sent) == len(absent.sent)
    assert sorted(hidden.sent) == sorted(absent.sent)
    read_for = [marker for marker in _HIDDEN_ONLY if any(marker in sql for sql, _ in hidden.sent)]
    assert read_for == _READS[dependents_only]


# The statement the stubbed edges read finds the key's three edges with.
_COUNTED = "SELECT from_key FROM counted_edges"


@pytest.fixture
def dependents_reads(monkeypatch: pytest.MonkeyPatch) -> tuple[_RoutedCH, list[str], set[str]]:
    """A store that answers every part of the whole answer, the key check and the two reads
    of the count stubbed, the edges read finding three edges through the store: the
    statements sent, the reads of the stubs, and the keys not served."""
    reads: list[str] = []
    unserved: set[str] = set()

    async def unserved_ends(org: str, namespace: str, keys: Any) -> set[str]:
        reads.append(f"key check {sorted(keys)}")
        await asyncio.sleep(0)  # a read the edges read can go out beside
        reads.append("key checked")
        return unserved & set(keys)

    async def counted_edges_into(org: str, namespace: str, key: str, **_: Any) -> list[str]:
        reads.append(f"edges into {key}")
        return [r["from_key"] for r in await ch.query_all(_COUNTED, {})]

    async def held_dependents(org: str, namespace: str, edges: list[str], **_: Any) -> int:
        reads.append(f"versions at {edges}")
        return len(edges)

    ch = _RoutedCH(
        {
            _COUNTED: [{"from_key": k} for k in ("a", "b", "c")],
            "memory_key IN {keys:Array(String)}": [{"memory_key": "plan", "classes": ["asserted"]}],
            "AND to_key = {key:String}": [{"memory_key": "plan", "relation": "supports"}],
            "loom.memory_versions": [{"version": 1, "status": "active"}],
            "has(derived_from, {k:String})": [{"session_id": "s3", "d": "2025-09-03"}],
            "loom.memory_belief_sources": [{"n": 2}],
            "loom.entity_edge_memories": [{"memory_key": "plan", "shared": ["parish"]}],
        }
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cur, "unserved_ends", unserved_ends)
    monkeypatch.setattr(cur, "counted_edges_into", counted_edges_into)
    monkeypatch.setattr(cur, "held_dependents", held_dependents)
    return ch, reads, unserved


async def test_the_dependents_alone_are_read_with_no_other_part_of_the_answer(
    dependents_reads: tuple[_RoutedCH, list[str], set[str]],
) -> None:
    """Fails when `dependents_only` still reads the whole answer: the versions, digests,
    links, evidence and related memories a dashboard count never prints, a dozen
    statements per key where the count needs the key check and its own reads. Fails too
    when the edges read waits for the key check, which adds the key check's time to the
    count's."""
    ch, reads, _ = dependents_reads
    inp = MemoryBacklinksInput(
        org="o", namespace="n", agent="-", memory_key="user_pref", dependents_only=True
    )
    out = await cur.handle_memory_backlinks(inp)
    assert out == MemoryBacklinksOutput(memory_key="user_pref", dependents_total=3)
    assert [sql for sql, _ in ch.calls] == [_COUNTED]
    assert sorted(reads) == [
        "edges into user_pref",
        "key check ['user_pref']",
        "key checked",
        "versions at ['a', 'b', 'c']",
    ]
    # The edges read goes out before the key check answers, the versions read after it.
    assert reads.index("edges into user_pref") < reads.index("key checked")
    assert reads[-1] == "versions at ['a', 'b', 'c']"


async def test_the_dependents_alone_of_a_key_not_served_are_0_after_its_edges_read(
    dependents_reads: tuple[_RoutedCH, list[str], set[str]],
) -> None:
    """Fails when `dependents_only` stops at the key check for a key whose rows the caller
    does not read, or reads on from its edges: stopping would tell such a key from one
    nothing names, whose edges are read and found as none, and a read of the versions at
    the edges' source keys, or the count, would tell of its dependents. It answers 0 after
    the key check and the edges read, the statements a served key's edges read sends."""
    ch, reads, unserved = dependents_reads
    inp = MemoryBacklinksInput(
        org="o", namespace="n", agent="-", memory_key="user_pref", dependents_only=True
    )
    await cur.handle_memory_backlinks(inp)
    sent = list(ch.calls)
    reads.clear()
    ch.calls.clear()
    unserved.add("user_pref")
    out = await cur.handle_memory_backlinks(inp)
    assert out == MemoryBacklinksOutput(memory_key="user_pref")
    # No versions read, and the edges read still goes out before the key check answers.
    assert sorted(reads) == ["edges into user_pref", "key check ['user_pref']", "key checked"]
    assert reads.index("edges into user_pref") < reads.index("key checked")
    assert ch.calls == sent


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
    from server.observability import degradations

    doc = RestingDocumentOut(namespace="docs", source_uri="runbook.md", title="Rollback runbook")
    asked: list[tuple[list[str], int]] = []

    async def resting(org, ns, keys, *, cap, ch):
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

    async def unread(org, ns, keys, *, cap, ch):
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
