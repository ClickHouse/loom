"""The coded copy of document vectors, `loom.chunk_ivf`, on a real ClickHouse, through the
server's own client: every chunk row that carries a vector has one copy row with its key,
identity, label columns, hidden flag and vector, after a batch (one of thousands of
chunks too), a move, a re-flag, a tag rewrite and a re-ingest by `knowledge.add`, and in
a namespace whose method is `hnsw` before and after its index is built; and every path
that removes chunk rows removes their copy rows, an erasure under a legal hold's filter
too, in its own org alone, and a namespace's erasure empties the chunks, the copy and the
index of the namespace.

The writes run in this process (`chunk_writes`). A chunk row keeps its vector, or stores
it in its copy row alone once every live replica runs the migration that moves it there
(`chunk_writes.vectors_dropped`), so a match compares the copy's vector with the chunk's
where the chunk holds one. The vectors take the width the migrator declared the table's
codec at on this ClickHouse, which refuses a whole insert that carries a vector of
another width.

A defect these fail on: a chunk with no copy row or two, a copy row of a stub, a copy
whose vector, author, labels or hidden flag differ from its chunk's, a copy that a write
to an indexed namespace or its index build leaves apart from the live chunks, a
re-ingest that drops the retired version's copy rows before its chunks or leaves them
after, a delete path that leaves a version's copy rows, an erasure that leaves the
person's rows in the chunks, the copy or the index or reaches another user, namespace or
org or a document a hold keeps,
a release that leaves the held rows, a statement on the table that names no org, a
retention window the copy does not share with its chunks, and a chunk outside a mirror
that keeps its vector once the fleet stores none, or a mirror's chunk that loses it.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import naming, pg
from server.core.ch import get_client, query_tag
from server.core.schema.vector_codec_ddl import codec_width
from server.erasure.app import saga_steps
from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import census, steps_memory
from server.erasure.store.mutations import doc_filter_scope
from server.knowledge.api.models_knowledge import KnowledgeAddInput, KnowledgeUpsertInput
from server.knowledge.app import chunk_writes, writes
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import document_purge, retired_purge
from server.operations.base import Role
from tests.integration import _in_process, _vector_index
from tests.integration._resources import unique_org

MODEL = "it-model"
COPY = "loom.chunk_ivf"
_SCOPE = "org = {org:String} AND namespace = {ns:String}"
# Copy rows, and chunk rows that carry a vector, of a namespace.
_COUNTS = (
    f"SELECT (SELECT count() FROM {COPY} WHERE {_SCOPE}) AS copies, "
    f"(SELECT count() FROM loom.chunks WHERE {_SCOPE} AND embedding_dim > 0) AS chunks"
)
# Copy rows whose chunk row, at the same key, holds the same identity, labels, hidden
# flag and width, and the same vector where it still holds one.
_MATCHED = (
    f"SELECT count() AS n FROM {COPY} AS v INNER JOIN loom.chunks AS c "
    "ON c.org = v.org AND c.namespace = v.namespace AND c.embedding_model = v.embedding_model "
    "AND c.source_uri = v.source_uri AND c.chunk_idx = v.chunk_idx "
    "AND c.doc_version = v.doc_version "
    "WHERE v.org = {org:String} AND v.namespace = {ns:String} "
    "AND c.embedding_dim = length(v.embedding) "
    "AND (empty(c.embedding) OR c.embedding = v.embedding) "
    "AND c.user_id = v.user_id AND c.agent = v.agent AND c.session_id = v.session_id "
    "AND c.hidden = v.hidden AND c.label_set_id = v.label_set_id "
    "AND c.reach_removed = v.reach_removed AND c.embed_input_sha256 = v.embed_input_sha256 "
    "AND v.set_id = 0 AND v.cid = 0 AND v.band = 0"
)
_BY_USER = f"SELECT user_id, count() AS n FROM {COPY} WHERE {_SCOPE} GROUP BY user_id"
_OF_VERSION = (
    f"SELECT count() AS n FROM {COPY} WHERE {_SCOPE} AND source_uri = {{uri:String}} "
    "AND doc_version = {v:UInt64}"
)
# The keys of a namespace's live chunk rows that carry a vector, of its copy rows and of
# its index rows, each led by its user.
_KEY = "user_id, embedding_model, source_uri, chunk_idx, doc_version, agent, session_id"
_RETIRED = (
    "(org, namespace, embedding_model, source_uri, doc_version) IN ("
    "SELECT org, namespace, embedding_model, source_uri, doc_version "
    f"FROM loom.chunk_supersessions WHERE {_SCOPE})"
)
_LIVE_KEYS = (
    f"SELECT {_KEY} FROM loom.chunks WHERE {_SCOPE} AND embedding_dim > 0 "
    f"AND doc_superseded_at IS NULL AND NOT {_RETIRED} ORDER BY {_KEY}"
)
_COPY_KEYS = f"SELECT {_KEY} FROM {COPY} WHERE {_SCOPE} ORDER BY {_KEY}"
# The copy rows of versions no supersession row retires, the copy's live rows.
_LIVE_COPY_KEYS = f"SELECT {_KEY} FROM {COPY} WHERE {_SCOPE} AND NOT {_RETIRED} ORDER BY {_KEY}"
# Rows of a namespace left in the chunks, the copy and the index.
_ROWS_LEFT = (
    f"SELECT (SELECT count() FROM loom.chunks WHERE {_SCOPE}) AS chunks, "
    f"(SELECT count() FROM {COPY} WHERE {_SCOPE}) AS copies, "
    f"(SELECT count() FROM loom.chunk_vectors WHERE {_SCOPE}) AS index_rows"
)
_INDEX_KEYS = f"SELECT {_KEY} FROM loom.chunk_vectors WHERE {_SCOPE} ORDER BY {_KEY}"
# Long enough for a few chunks a document.
_TEXT = (
    "Rotate the signing keys.\n\n"
    + "Retire the old key once every replica holds the new one. " * 60
)


@pytest.fixture(autouse=True)
async def _stores_connected() -> AsyncIterator[None]:
    async with _in_process.stores():
        yield


async def _width() -> int:
    """The width the table's codec was declared at; any width on a plain column."""
    row = await get_client().query_one(
        "SELECT compression_codec FROM system.columns WHERE database = currentDatabase() "
        "AND table = 'chunk_ivf' AND name = 'embedding'"
    )
    return codec_width(str((row or {}).get("compression_codec") or "")) or 16


def _chunk(
    org: str,
    namespace: str,
    uri: str,
    idx: int,
    width: int,
    *,
    user: str = "alice",
    version: int = 1,
    **over: Any,
) -> chunks_repo.ChunkInsertRow:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "source_uri": uri,
        "chunk_idx": idx,
        "content": f"Passage {idx} of {uri}.",
        "context": "",
        "tags": [],
        "doc_metadata": "{}",
        "chunk_metadata": '{"revision":1}',
        "ingested_at": now,
        "doc_superseded_at": None,
        "doc_version": version,
        "embedding_model": MODEL,
        "embedding_dim": width,
        # A vector of its own for each chunk, exact in BFloat16.
        "embedding": [float((idx + k) % 5) / 4 for k in range(width)],
        "created_at": now,
        "content_sha256": uuid.uuid4().hex,
        "agent": "writer",
        "user_id": user,
        "session_id": "s-1",
        "source_class": "user",
        "keys": [],
        "embed_input_sha256": f"{uri}#{idx}",
        "hidden_reason": "",
        "hidden_passage": "",
        "hidden": 0,
        "embed_last_error": "",
        "label_set_id": 0,
        "reach_removed": [],
    }
    return row | over  # type: ignore[return-value]


async def _write(org: str, namespace: str, uri: str, n: int, width: int, **over: Any) -> None:
    rows = [_chunk(org, namespace, uri, i, width, **over) for i in range(n)]
    assert await chunk_writes.insert_chunks(rows) == n


async def _one(sql: str, **params: Any) -> dict[str, Any]:
    return dict(await get_client().query_one(sql, params) or {})


async def _each_chunk_copied_once(org: str, namespace: str) -> int:
    """The copy rows of the namespace, one for each chunk row that carries a vector, each
    matching its chunk."""
    counts = await _one(_COUNTS, org=org, ns=namespace)
    assert int(counts["copies"]) == int(counts["chunks"]), counts
    assert int((await _one(_MATCHED, org=org, ns=namespace))["n"]) == int(counts["copies"])
    return int(counts["copies"])


async def _by_user(org: str, namespace: str) -> dict[str, int]:
    rows = await get_client().query_all(_BY_USER, {"org": org, "ns": namespace})
    return {str(r["user_id"]): int(r["n"]) for r in rows}


async def test_every_chunk_that_carries_a_vector_has_one_copy_row() -> None:
    """A batch's chunks, a hidden one and labelled ones among them, each have a copy row
    with their own key, identity, labels, hidden flag and vector; a stub has none."""
    org, width = unique_org("ivf-rows"), await _width()
    rows = [
        _chunk(org, "docs", "doc://a.md", 0, width),
        _chunk(org, "docs", "doc://a.md", 1, width, hidden=1, hidden_reason="css_hidden"),
        _chunk(org, "docs", "doc://a.md", 2, width, label_set_id=7, reach_removed=["docs#1:r"]),
        _chunk(org, "docs", "doc://b.md", 0, width, user="bob"),
        _chunk(org, "docs", "doc://b.md", 1, width, embedding_dim=0, embedding=[]),
    ]
    assert await chunk_writes.insert_chunks(rows) == 5
    assert await _each_chunk_copied_once(org, "docs") == 4
    assert await _by_user(org, "docs") == {"alice": 3, "bob": 1}


# Each chunk row of an org: its width, and the values its vector holds.
_STORED = (
    "SELECT namespace, chunk_idx, embedding_dim, length(embedding) AS held "
    "FROM loom.chunks WHERE org = {org:String}"
)


@pytest.mark.parametrize("dropped", [False, True])
async def test_a_chunk_outside_a_mirror_stores_its_vector_in_its_copy_row_alone(
    dropped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once every live replica runs the migration that moves the vector into the copy
    (`chunk_writes.vectors_dropped`), a chunk stores an empty vector beside its real
    width and its copy row holds the vector, but an access mirror's chunk keeps its own;
    before it, every chunk keeps its vector. Either way each chunk has one copy row."""

    async def fleet_stores_none() -> bool:
        return dropped

    monkeypatch.setattr(chunk_writes, "vectors_dropped", fleet_stores_none)
    org, width, mirror = unique_org("ivf-dropped"), await _width(), naming.new_mirror_name()
    rows = [_chunk(org, ns, "doc://a.md", i, width) for ns in ("docs", mirror) for i in range(2)]
    assert await chunk_writes.insert_chunks(rows) == 4
    stored = await get_client().query_all(_STORED, {"org": org})
    held = 0 if dropped else width
    assert {
        (r["namespace"], int(r["chunk_idx"])): (int(r["embedding_dim"]), int(r["held"]))
        for r in stored
    } == {
        ("docs", 0): (width, held),
        ("docs", 1): (width, held),
        (mirror, 0): (width, width),
        (mirror, 1): (width, width),
    }
    for namespace in ("docs", mirror):
        assert await _each_chunk_copied_once(org, namespace) == 2


async def test_a_move_a_reflag_and_a_tag_rewrite_copy_their_copy_rows() -> None:
    """Each copy of chunk rows writes the copy rows of the rows it copies, at the version
    it gives them, from the vectors, labels and hidden flags of those rows: a re-flag's
    hidden flags are its flags'."""
    org, width = unique_org("ivf-copies"), await _width()
    await _write(org, "src", "doc://moved.md", 3, width, label_set_id=9)
    await _write(org, "docs", "doc://flagged.md", 3, width)
    await _write(org, "docs", "doc://tagged.md", 2, width)

    assert await chunk_writes.copy_revision(
        org,
        "src",
        "doc://moved.md",
        revision=1,
        upto_version=1,
        to_namespace="dst",
        to_version=2,
        to_revision=1,
    )
    assert await _each_chunk_copied_once(org, "dst") == 3

    flags = chunks_repo.ChunkFlags(
        idx=(0, 1, 2), reason=("", "css_hidden", ""), passage=("", "p" * 64, ""), hidden=(0, 1, 0)
    )
    assert await chunk_writes.copy_revision(
        org,
        "docs",
        "doc://flagged.md",
        revision=1,
        upto_version=1,
        to_namespace="docs",
        to_version=3,
        to_revision=2,
        flags=flags,
    )
    hidden = await get_client().query_all(
        f"SELECT chunk_idx, hidden FROM {COPY} WHERE {_SCOPE} AND doc_version = 3 "
        "ORDER BY chunk_idx",
        {"org": org, "ns": "docs"},
    )
    assert [(int(r["chunk_idx"]), int(r["hidden"])) for r in hidden] == [(0, 0), (1, 1), (2, 0)]

    move = chunks_repo.RevisionMove(
        "doc://tagged.md", revision=1, upto_version=1, to_version=4, tags=["x"]
    )
    assert await chunk_writes.copy_revisions(org, "docs", [move])
    assert int((await _one(_OF_VERSION, org=org, ns="docs", uri="doc://tagged.md", v=4))["n"]) == 2
    # the batch's 5 rows, the re-flag's 3 and the rewrite's 2
    assert await _each_chunk_copied_once(org, "docs") == 10


@pytest.mark.slow
async def test_a_batch_of_thousands_of_chunks_has_one_copy_row_each() -> None:
    """One write of 3,000 chunks, half of them bob's, puts one copy row for each in the
    copy, in one statement; a user's erasure leaves the user no row in the chunks or the
    copy, and bob's rows stay."""
    org, width = unique_org("ivf-batch"), await _width()
    # A few vectors, shared by the rows: 3,000 lists as wide as the codec are a lot of memory.
    vectors = [[float((i + k) % 5) / 4 for k in range(width)] for i in range(5)]
    rows = [
        _chunk(
            org,
            "docs",
            f"doc://{doc}.md",
            idx,
            width,
            user="bob" if doc % 2 else "alice",
            embedding=vectors[idx % 5],
        )
        for doc in range(30)
        for idx in range(100)
    ]
    assert await chunk_writes.insert_chunks(rows) == 3_000
    assert await _each_chunk_copied_once(org, "docs") == 3_000
    assert await _by_user(org, "docs") == {"alice": 1_500, "bob": 1_500}

    await steps_memory.delete_chunks_by_user(org, "alice")
    assert await _vector_index.delete_user_copies(org, "alice") == 1_500
    residue = await census.table_residue(
        org, "user_id", "alice", contact_keys=[], spellings=["alice"]
    )
    assert (residue["loom.chunks"], residue[COPY]) == (0, 0)
    assert await _each_chunk_copied_once(org, "docs") == 1_500
    assert await _by_user(org, "docs") == {"bob": 1_500}


async def _keys(sql: str, org: str, namespace: str) -> list[tuple[Any, ...]]:
    rows = await get_client().query_all(sql, {"org": org, "ns": namespace})
    return [tuple(r.values()) for r in rows]


async def _copy_is_the_live_chunks(org: str, namespace: str) -> list[tuple[Any, ...]]:
    """The namespace's copy rows are its live chunk rows that carry a vector, once each,
    each matching its chunk; their keys."""
    live = await _keys(_LIVE_KEYS, org, namespace)
    assert live, f"{namespace} holds no live chunk"
    assert await _keys(_COPY_KEYS, org, namespace) == live
    assert await _each_chunk_copied_once(org, namespace) == len(live)
    return live


@contextlib.contextmanager
def _as_writer(org: str, namespace: str, user: str) -> Iterator[None]:
    """Calls made as end user `user`, a writer of the namespace."""
    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=f"{user}@example.com",
            org=org,
            namespaces=(namespace,),
            roles=(Role.WRITER,),
            is_service_account=False,
            read_user_id=user,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _upsert(org: str, namespace: str, uri: str, user: str) -> None:
    """`knowledge.upsert` of a document of a few chunks, as end user `user`."""
    with _as_writer(org, namespace, user):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org, namespace=namespace, source_uri=uri, content=_TEXT, title="Runbook"
            )
        )
    assert out.written, out


async def _add(org: str, namespace: str, uri: str, content: str) -> None:
    """`knowledge.add` of a document's text, as end user alice."""
    with _as_writer(org, namespace, "alice"):
        out = await writes.handle_knowledge_add(
            KnowledgeAddInput(
                org=org, namespace=namespace, source_uri=uri, content=content, title="Runbook"
            )
        )
    assert out.written, out


async def _no_wait(_seconds: float) -> None:
    pass


async def test_a_reingested_document_keeps_the_copy_rows_of_its_chunk_rows() -> None:
    """`knowledge.add` of new text at an address writes the new version's copy rows and
    retires the old version, whose chunk rows and copy rows both stay: the copy holds one
    row for each chunk row, and its live rows are the live chunks. The retired-version
    purge then deletes the old version's copy rows with its chunks."""
    org = unique_org("ivf-reingest")
    await _add(org, "docs", "doc://a.md", _TEXT)
    first = await _copy_is_the_live_chunks(org, "docs")
    await _add(org, "docs", "doc://a.md", _TEXT.replace("Rotate", "Revoke"))

    live = await _keys(_LIVE_KEYS, org, "docs")
    assert live and {k[4] for k in live}.isdisjoint({k[4] for k in first})
    assert await _keys(_LIVE_COPY_KEYS, org, "docs") == live
    assert await _each_chunk_copied_once(org, "docs") == len(first) + len(live)

    retired = sorted({(str(k[1]), str(k[2]), int(k[4])) for k in first})
    await retired_purge.delete_chunks(get_client(), org, "docs", retired)
    await retired_purge.delete_copies(get_client(), org, "docs", retired)
    assert await _copy_is_the_live_chunks(org, "docs") == live


async def test_an_indexed_namespace_holds_its_live_chunks_in_the_copy_and_the_index() -> None:
    """In a namespace whose method is `hnsw`, the copy holds the live chunks the op wrote
    before the index is built and once the build reports it ready, when the index holds
    them too. A user's erasure removes the user's rows from the copy and the index: the
    copy keeps the other user's rows, the index of a namespace the user never wrote, whose
    build began before its writes, keeps the rows they copied into it, and the index built
    again holds the other user's live chunks."""
    org = unique_org("ivf-graph")
    for namespace in ("graph", "bobs"):
        await _vector_index.set_method(org, namespace)
    await _vector_index.begin_build(org, "bobs")
    await _upsert(org, "graph", "doc://a.md", "alice")
    await _upsert(org, "graph", "doc://b.md", "alice")
    await _upsert(org, "graph", "doc://c.md", "bob")
    await _upsert(org, "bobs", "doc://c.md", "bob")
    live = await _copy_is_the_live_chunks(org, "graph")
    assert {user for user, *_ in live} == {"alice", "bob"}
    model = str(live[0][1])

    ready = await _vector_index.build_until_ready(org, "graph", model=model)
    assert ready.detail["rows"] == len(live)
    assert await _copy_is_the_live_chunks(org, "graph") == live
    assert await _keys(_INDEX_KEYS, org, "graph") == live
    # Two hours on: no fill statement of the build can still commit, so the build after
    # the erasure waits for none.
    await _vector_index.audit_due(org, "graph")

    steps = dict(saga_steps.USER_STEPS)
    await steps["chunks.supersede"](org, "alice")
    alices = [k for k in live if k[0] == "alice"]
    assert await steps["chunk_ivf.recentre"](org, "alice") == len(alices)
    await saga_steps._step_drop_chunk_vectors_by_user(org, "alice", sleep=_no_wait)

    bobs = [k for k in live if k[0] == "bob"]
    assert await _copy_is_the_live_chunks(org, "graph") == bobs
    assert await _keys(_INDEX_KEYS, org, "graph") == []
    assert await _keys(_INDEX_KEYS, org, "bobs") == await _copy_is_the_live_chunks(org, "bobs")
    await _vector_index.build_until_ready(org, "graph", model=model)
    assert await _keys(_INDEX_KEYS, org, "graph") == bobs


async def test_a_namespace_erasure_empties_the_chunks_the_copy_and_the_index() -> None:
    """A namespace's erasure, its steps in their order, leaves no row of the namespace in
    `chunks`, `chunk_ivf` or `chunk_vectors`, and the census counts none in any of them.
    Another namespace of the org keeps its rows in all three."""
    org = unique_org("ivf-ns-erase")
    for namespace in ("team", "kept"):
        await _vector_index.set_method(org, namespace)
    await _upsert(org, "team", "doc://a.md", "alice")
    await _upsert(org, "team", "doc://b.md", "bob")
    await _upsert(org, "kept", "doc://a.md", "alice")
    for namespace in ("team", "kept"):
        live = await _copy_is_the_live_chunks(org, namespace)
        await _vector_index.build_until_ready(org, namespace, model=str(live[0][1]))
        assert await _keys(_INDEX_KEYS, org, namespace) == live
    kept = await _keys(_LIVE_KEYS, org, "kept")

    steps = dict(saga_steps.NAMESPACE_STEPS)
    await steps["chunks.supersede"](org, "team")
    await steps["chunk_ivf.recentre"](org, "team")
    await saga_steps._step_drop_chunk_vectors_by_ns(org, "team", sleep=_no_wait)

    assert await _one(_ROWS_LEFT, org=org, ns="team") == {"chunks": 0, "copies": 0, "index_rows": 0}
    residue = await census.table_residue(org, "namespace", "team")
    assert [residue[t] for t in ("loom.chunks", COPY, "loom.chunk_vectors")] == [0, 0, 0]
    assert await _copy_is_the_live_chunks(org, "kept") == kept
    assert await _keys(_INDEX_KEYS, org, "kept") == kept


async def _purge_residue(org: str, uri: str) -> dict[str, int]:
    """What a whole purge of the address, removed now, counts as left of it."""
    now = datetime.now(UTC).replace(tzinfo=None)
    left = await document_purge.residue_by_uri(
        org, "docs", [uri], removed_doc_ids={uri: ["d-1"]}, removed_at={uri: now}
    )
    return left.get(uri, {})


async def test_each_delete_of_chunk_rows_deletes_their_copy_rows() -> None:
    """A delete of versions (a document purge's, a write's own erased chunks, a move's
    take-back) and the retired-version purge each delete the copy rows of the versions
    whose chunks they delete, and the document purge counts what is left."""
    org, width = unique_org("ivf-purge"), await _width()
    await _write(org, "docs", "doc://old.md", 2, width, version=1)
    await _write(org, "docs", "doc://old.md", 2, width, version=2)
    await _write(org, "docs", "doc://kept.md", 2, width)
    residue = await _purge_residue(org, "doc://old.md")
    assert residue[COPY] == 4

    await chunks_repo.delete_versions(org, "docs", [("doc://old.md", 1)])
    assert int((await _one(_OF_VERSION, org=org, ns="docs", uri="doc://old.md", v=1))["n"]) == 0
    retired = [(MODEL, "doc://old.md", 2)]
    await retired_purge.delete_chunks(get_client(), org, "docs", retired)
    await retired_purge.delete_copies(get_client(), org, "docs", retired)
    assert COPY not in await _purge_residue(org, "doc://old.md")
    assert await _each_chunk_copied_once(org, "docs") == 2


async def test_an_erasure_deletes_the_copy_rows_of_its_scope_alone() -> None:
    """A user's erasure deletes the user's copy rows in every namespace of the org and
    passes the census; a namespace's deletes every row of the namespace. Another user,
    namespace and org, which writes the same addresses, keep theirs. Every statement on
    the table that reads or deletes rows names the org."""
    org, other, width = unique_org("ivf-erase"), unique_org("ivf-erase-other"), await _width()
    await _write(org, "team", "doc://a.md", 3, width)
    await _write(org, "team", "doc://b.md", 2, width, user="bob")
    await _write(org, "kept", "doc://a.md", 2, width)
    await _write(other, "team", "doc://a.md", 2, width)

    # The erasure's statements run under a tag of their own; the test's reads do not.
    tag = f"test.chunk-ivf.{uuid.uuid4().hex[:8]}"
    with query_tag(tag):
        erased = await _vector_index.delete_user_copies(org, "alice")
        residue = await census.table_residue(
            org, "user_id", "alice", contact_keys=[], spellings=["alice"]
        )
    assert erased == 5 and residue[COPY] == 0
    assert await _by_user(org, "team") == {"bob": 2}
    assert await _by_user(org, "kept") == {}
    assert await _by_user(other, "team") == {"alice": 2}

    with query_tag(tag):
        erased = await steps_memory.delete_chunk_ivf_by_namespace(org, "team")
        residue = await census.table_residue(org, "namespace", "team")
    assert erased == 2 and residue[COPY] == 0
    assert await _by_user(other, "team") == {"alice": 2}

    ch = get_client()
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    statements = await ch.query_all(
        "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
        "AND log_comment LIKE {tag:String} AND has(tables, {table:String})",
        {"tag": f"{tag}%", "table": COPY},
    )
    assert statements
    for row in statements:
        assert f"org = '{org}'" in row["query"], row["query"][:300]


async def test_a_held_document_keeps_its_copy_rows_until_its_release() -> None:
    """Under a legal hold's filter a namespace's erasure leaves the copy rows of the held
    document, and the release's filter, which names that document alone, deletes them."""
    org, width = unique_org("ivf-held"), await _width()
    await _write(org, "team", "doc://held.md", 3, width)
    await _write(org, "team", "doc://free.md", 2, width)
    held = await _one(
        "SELECT cityHash64({ns:String}, {uri:String}) AS key", ns="team", uri="doc://held.md"
    )
    keys = ((int(held["key"]),),)

    with doc_filter_scope(DocFilter(mode="exclude", doc_keys=keys, namespaces=("team",))):
        assert await steps_memory.delete_chunk_ivf_by_namespace(org, "team") == 2
    assert await _by_user(org, "team") == {"alice": 3}

    with doc_filter_scope(
        DocFilter(mode="include", doc_keys=keys, docs=(("team", "doc://held.md"),))
    ):
        assert await steps_memory.delete_chunk_ivf_by_namespace(org, "team") == 3
    assert await _by_user(org, "team") == {}


async def _settled() -> None:
    """Wait until neither table holds an unfinished mutation: a retention pass defers a
    table's ALTER behind one."""
    for _ in range(240):
        row = await _one(
            "SELECT count() AS n FROM system.mutations WHERE database = currentDatabase() "
            "AND is_done = 0 AND table IN ('chunks', 'chunk_ivf')"
        )
        if not int(row.get("n") or 0):
            return
        await asyncio.sleep(0.5)
    raise AssertionError("loom.chunks or loom.chunk_ivf still holds an unfinished mutation")


@pytest.fixture
async def retention_windows() -> AsyncIterator[Callable[..., Awaitable[None]]]:
    """One retention pass with the windows a test names; every TTL it set is removed
    after the test."""
    from server.settings import settings
    from server.storage import retention_overrides

    async def run(overrides: list[dict[str, Any]] | None = None, **days: int) -> None:
        await _settled()
        zero = {
            name: 0
            for name in type(settings).model_fields
            if name.startswith(("retention_", "tiering_")) and name.endswith("_days")
        }
        await retention_overrides.apply(
            settings.model_copy(update={**zero, **days}),
            ch=get_client(),
            namespace_overrides=overrides or [],
            leader=True,
        )

    try:
        yield run
    finally:
        await run()


async def _ttl(table: str) -> str:
    """The table's TTL clause, '' for none."""
    full = str(
        (
            await _one(
                "SELECT engine_full FROM system.tables WHERE database = currentDatabase() "
                "AND name = {name:String}",
                name=table,
            )
        )["engine_full"]
    )
    return full.split(" TTL ", 1)[1].split(" SETTINGS ", 1)[0] if " TTL " in full else ""


async def _copy_and_chunks_ttl(
    retention_windows: Callable[..., Awaitable[None]],
) -> tuple[str, str, str]:
    """One retention pass with the chunks' window at 7300 days and a namespace's
    `retention_days` at 30: the namespace's org, the TTL of `loom.chunks` and the copy's."""
    org = unique_org("ivf-ttl")
    override = {"org": org, "namespace": "docs", "retention_days": 30, "warm_days": 0}
    await retention_windows([override], retention_chunks_days=7300)
    return org, await _ttl("chunks"), await _ttl("chunk_ivf")


def _holds_namespace_window(ttl: str, org: str) -> bool:
    return f"org = '{org}'" in ttl and "toIntervalDay(30)" in ttl


@pytest.mark.destructive
async def test_the_copy_keeps_the_retention_window_of_its_chunks(
    retention_windows: Callable[..., Awaitable[None]],
) -> None:
    """The copy takes the same TTL as `loom.chunks`, the chunks' window included."""
    _, chunks_ttl, copy_ttl = await _copy_and_chunks_ttl(retention_windows)
    assert copy_ttl == chunks_ttl
    assert "toIntervalDay(7300)" in copy_ttl


@pytest.mark.destructive
@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority holds the namespace window back")
async def test_the_copy_keeps_the_retention_window_of_its_namespace(
    retention_windows: Callable[..., Awaitable[None]],
) -> None:
    """A namespace's `retention_days` reaches the copy's TTL."""
    org, _, copy_ttl = await _copy_and_chunks_ttl(retention_windows)
    assert _holds_namespace_window(copy_ttl, org)


@pytest.mark.destructive
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's retention windows")
async def test_the_postgres_authority_keeps_the_namespace_window_off_the_copy(
    retention_windows: Callable[..., Awaitable[None]],
) -> None:
    """Under the Postgres authority a namespace's `retention_days` stays off the copy's
    TTL, as it stays off the chunks'."""
    org, _, copy_ttl = await _copy_and_chunks_ttl(retention_windows)
    assert not _holds_namespace_window(copy_ttl, org)
