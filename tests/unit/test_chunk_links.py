"""Chunk provenance rows in loom.memory_chunk_sources: the cross product
`write_memory_chunks` writes. Every writer and the export's read go through
`server.memory.app.chunk_links`, and erasure tombstones the table. CH-free."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from server.erasure.store import census as erasure_census
from server.erasure.store import steps_graph as graph_steps
from server.memory.app import chunk_links as cl

NOW = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
CHUNKS = [(0, "a" * 64, 1, 10), (1, "b" * 64, 8, 20), (2, "c" * 64, 30, 40)]
KEYS = ["k1", "k2", "k1"]  # a repeated key: the writer's list is not deduplicated
REFS = [(1, 9, "e1"), (9, 25, "e2"), (100, 200, "e9")]  # e9 overlaps no chunk


def _prov(**over: Any) -> list[dict[str, Any]]:
    args: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "ag",
        "session_id": "s1",
        "chunks": CHUNKS,
        "parent_keys": KEYS,
        "evidence_refs": REFS,
        "now": NOW,
    }
    return cl.provenance_rows(**{**args, **over})


def test_rows_are_the_cross_product_of_chunks_keys_and_overlapping_turns() -> None:
    rows = _prov()
    # chunks 0 and 1 overlap e1 and e2; chunk 2 overlaps nothing -> [None]
    per_chunk = {0: 2, 1: 2, 2: 1}
    assert len(rows) == sum(len(KEYS) * n for n in per_chunk.values()) == 15
    assert {r_["memory_key"] for r_ in rows} == {"k1", "k2"}
    assert [r_["evidence_id"] for r_ in rows if r_["chunk_index"] == 2] == [None, None, None]
    assert all(r_["content_sha256"] and r_["line_end"] >= r_["line_start"] for r_ in rows)


def test_rows_without_parents_or_evidence_keep_the_placeholders() -> None:
    rows = _prov(agent="", session_id="s", chunks=CHUNKS[:1], parent_keys=[], evidence_refs=[])
    assert rows == [
        {
            "org": "o",
            "namespace": "n",
            "agent": "",
            "session_id": "s",
            "chunk_index": 0,
            "content_sha256": "a" * 64,
            "memory_key": "",
            "evidence_id": None,
            "line_start": 1,
            "line_end": 10,
            "created_at": NOW,
            "tombstoned_at": None,
        }
    ]


def test_import_rows_are_one_per_chunk_per_non_empty_key() -> None:
    """Fails when a chunk with no user writes a link that names no chunk: the link table
    would keep one link per position and key, with its last writer's hash."""
    chunk = dict(
        org="o",
        namespace="n",
        agent="ag",
        session_id="s1",
        chunk_index=0,
        content_sha256="a" * 64,
        line_start=1,
        line_end=10,
        created_at=NOW,
    )
    rows = cl.import_link_rows(
        [
            ({**chunk, "import_user_id": "a"}, ["k1", "k2", "k1"]),
            ({**chunk, "import_user_id": "b", "chunk_index": 1}, ["k2", ""]),
            ({**chunk, "import_user_id": "", "session_id": "s2"}, ["k3"]),
        ]
    )
    # A link with no user names its chunk by the first half of its hash; a bound one by
    # its importer and hash, which the table's sort key holds.
    assert [(r["import_user_id"], r["memory_key"], r["evidence_id"]) for r in rows] == [
        ("a", "k1", None),
        ("a", "k2", None),
        ("b", "k2", None),
        ("", "k3", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    ]


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), dict(params or {})))
        return self.rows


def test_export_keys_read_per_chunk() -> None:
    """Fails when an address with a hash is answered with another hash's keys, an address
    with no hash with a key of a link that names its chunk or with less than every key at
    its position of the links that name none, or an address with no link with any key. A
    bound importer's links are its own."""

    def link(
        ns: str, owner: str, sha: str, keys: list[str], unnamed: bool = False
    ) -> dict[str, Any]:
        return {
            "namespace": ns,
            "session_id": "s1",
            "chunk_index": 0,
            "import_user_id": owner,
            "link_hash": sha,
            "unnamed": unnamed,
            "memory_keys": keys,
        }

    ch = _CH(
        [
            link("n~derived", "", "a", ["k2", "k1"]),
            link("n~derived", "", "a", ["k6"], unnamed=True),
            link("n~derived", "", "b", ["k3"], unnamed=True),
            link("n~derived", "", "c", ["k7"]),
            link("n~derived", "u", "a", ["k4"]),
            link("n", "", "a", ["k5"]),
        ]
    )
    asked = [
        ("n~derived", "s1", 0, "", "a"),
        ("n~derived", "s1", 0, "", ""),
        ("n~derived", "s1", 0, "u", "a"),
        ("n~derived", "s1", 0, "u", "b"),
        ("n~derived", "s1", 1, "", ""),
    ]
    links = asyncio.run(cl.chunk_memory_keys(ch, org="o", chunks=asked))
    assert links == {
        ("n~derived", "s1", 0, "", "a"): ["k1", "k2", "k6"],
        ("n~derived", "s1", 0, "", ""): ["k3", "k6"],
        ("n~derived", "s1", 0, "u", "a"): ["k4"],
    }
    sql, params = ch.calls[0]
    assert f"FROM {cl.SOURCES_TABLE} FINAL" in sql
    assert "GROUP BY namespace, session_id, chunk_index" in sql and "PREWHERE" not in sql
    assert (params["names"], params["sessions"]) == (["n~derived"], ["s1"])


def test_export_keys_with_no_chunks_reads_nothing() -> None:
    ch = _CH([])
    assert asyncio.run(cl.chunk_memory_keys(ch, org="o", chunks=[])) == {}
    assert ch.calls == []


def test_retry_builds_what_the_write_path_would_have() -> None:
    """The projection-failure retry and the extraction writer share the
    builder, so for the same chunks, keys and refs they produce the same rows."""
    assert _prov() == _prov(chunks=list(CHUNKS), parent_keys=list(KEYS), evidence_refs=list(REFS))


def test_a_chunk_retry_links_its_chunks_to_the_turns_it_writes_them_from(monkeypatch) -> None:
    """The retry of a failed chunk write reads the request's turns from their evidence
    rows and hands the chunk writer each turn's evidence id, so the links it writes name
    the turns each chunk copies, as the first write's do, and the class those turns
    store, which its chunk rows take: memory.ask's probation reads a chunk by it. A turn
    with no text is no message and gives no id or class. Fails when the retry hands over
    no ids, and its links name no turn."""
    from types import SimpleNamespace

    from server.memory.app import chunk_projection, projection_failures

    ch = _CH(
        [
            {**turn, "user_id": "u1", "evidence_id": evidence_id, "source_class": stored}
            for turn, evidence_id, stored in [
                ({"role": "user", "content": "first"}, "e1", "extracted"),
                ({"role": "user", "content": "  "}, "e2", "external"),
                ({"role": "assistant", "content": "second"}, "e3", "derived"),
            ]
        ]
    )
    written: dict[str, Any] = {}

    async def write(_input: Any, msgs: list[dict[str, str]], **kw: Any) -> None:
        written.update(kw, msgs=msgs)

    monkeypatch.setattr(chunk_projection, "write_memory_chunks", write)
    failure = SimpleNamespace(
        org="o",
        namespace="n",
        agent="ag",
        projection="memory_chunks",
        memory_keys=["k1"],
        source_resource_id="memory.set_from_messages:s1:-",
        payload={},
    )
    asyncio.run(projection_failures._retry_memory_chunks(failure, ch=ch))
    assert [m["content"] for m in written["msgs"]] == ["first", "second"]
    assert written["evidence_ids"] == ["e1", "e3"]
    assert written["source_class"] == "derived"
    refs = chunk_projection.message_line_evidence_refs(written["msgs"], written["evidence_ids"])
    assert refs == [(1, 1, "e1"), (2, 2, "e3")]
    assert "toString(evidence_id) AS evidence_id" in ch.calls[0][0]


class _ErasureCH:
    def __init__(self) -> None:
        self.execute_calls: list[str] = []

    async def query_one(self, sql, params=None):
        return {"n": 1}

    async def execute(self, sql, params=None):
        self.execute_calls.append(" ".join(sql.split()))

    async def query_all(self, sql, params=None):
        if "system.mutations" not in sql:  # the user's memory keys
            return [{"namespace": "ns", "memory_key": "k"}]
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


def test_erasure_deletes_the_provenance_tables_in_both_scopes() -> None:
    assert graph_steps._SOURCE_LINK_TABLES == (
        "loom.memory_belief_sources",
        "loom.memory_chunk_sources",
    )
    for run in (
        lambda ch: graph_steps.delete_source_links_by_namespace("o", "ns", ch=ch),
        lambda ch: graph_steps.delete_source_links_by_user("o", "alice", ch=ch),
    ):
        ch = _ErasureCH()
        asyncio.run(run(ch))
        # mutations: neither table is in LIGHTWEIGHT_PURGE_TABLES
        assert [s.split()[:4] for s in ch.execute_calls] == [
            ["ALTER", "TABLE", t, "DELETE"] for t in graph_steps._SOURCE_LINK_TABLES
        ]
    assert "loom.memory_chunk_sources" in erasure_census.census_tables("user_id")
