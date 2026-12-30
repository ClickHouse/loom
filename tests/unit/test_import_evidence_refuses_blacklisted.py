"""memory.import_evidence refuses blacklisted text the way memory.bulk_set does: the
matching chunk or digest is dropped (counted in `skipped`, its pattern's hit noted) and the
rest of the batch is written. A chunk or digest that holds a text a previous deletion
refuses is dropped the same way and named in `forgotten_chunks` or `forgotten_digests`;
the refusal policy is a stand-in that answers as `loom.memory_refusals` does."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    EvidenceDigest,
    MemoryImportEvidenceInput,
    MemoryImportEvidenceOutput,
)
from server.memory.store.refusals import ErasureUnfinished
from tests.unit._fake_credentials import AWS_KEY_ID
from tests.unit.evidence_import_world import SECRET, VECTOR, Embedder, ImportCH
from tests.unit.evidence_import_world import wired as wired  # the fixture
from tests.unit.test_extraction_refused_facts import DeletedValues

DELETED = "The retired phrase is copper lark"
QUOTED = f"The user said: {DELETED}"


class _Target(DeletedValues):
    """A target whose writer deleted each of `values`: its refusal policy, and the rows
    inserted into it by table."""

    def __init__(self, *values: Any, **more: Any) -> None:
        super().__init__(*values, **more)
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.setdefault(table, []).extend(rows)

    def stored(self, table: str, column: str) -> list[Any]:
        return [row[column] for row in self.inserts.get(table, [])]


@pytest.mark.asyncio
async def test_blacklisted_chunks_and_digests_are_dropped_not_written(wired) -> None:
    from server.memory.api.models_evidence_transfer import (
        EvidenceChunk,
        EvidenceDigest,
        MemoryImportEvidenceInput,
    )
    from server.memory.app.chunk_links import SOURCES_TABLE
    from server.memory.app.evidence_transfer import handle_memory_import_evidence

    ch, hits = wired
    out = await handle_memory_import_evidence(
        MemoryImportEvidenceInput(
            org="acme",
            namespace="ns",
            agent="a",
            chunks=[
                EvidenceChunk(
                    session_id="s1",
                    chunk_index=0,
                    content="the parade was fun",
                    memory_keys=["user_parade"],
                ),
                EvidenceChunk(
                    session_id="s1",
                    chunk_index=1,
                    content=f"my key is {SECRET}",
                    memory_keys=["user_key"],
                ),
            ],
            digests=[
                EvidenceDigest(
                    session_id="s1",
                    summary_text="a parade happened",
                    key_facts=["a parade happened"],
                    derived_from=["source:s1"],
                ),
                EvidenceDigest(session_id="s2", summary_text=f"key {SECRET} shared"),
                # key_facts are stored on the row too, so they are checked as well.
                EvidenceDigest(session_id="s3", summary_text="ok", key_facts=[SECRET]),
            ],
        )
    )

    stored = [r["content"] for r in ch.inserts.get("loom.memory_chunks", [])]
    stored += [r["summary_text"] for r in ch.inserts.get("loom.session_summaries", [])]
    assert stored == ["the parade was fun", "a parade happened"]
    assert (out.chunks_written, out.digests_written, out.skipped) == (1, 1, 3)
    # The refused chunk's evidence link is not written either.
    assert "user_key" not in repr(ch.inserts.get(SOURCES_TABLE, []))
    assert hits == ["p-1", "p-1", "p-1"]


@pytest.mark.asyncio
async def test_a_chunk_the_blacklist_could_not_check_is_counted_apart(wired) -> None:
    """Past the request's regex budget a chunk is skipped, and `unchecked` says so: the
    same chunk in a smaller request is checked."""
    from server.memory.api.models_evidence_transfer import EvidenceChunk, MemoryImportEvidenceInput
    from server.memory.app.evidence_transfer import handle_memory_import_evidence

    out = await handle_memory_import_evidence(
        MemoryImportEvidenceInput(
            org="acme",
            namespace="ns",
            agent="a",
            chunks=[
                EvidenceChunk(session_id="s1", chunk_index=0, content="too long to check"),
                EvidenceChunk(session_id="s1", chunk_index=1, content=f"my key is {SECRET}"),
            ],
        )
    )
    assert (out.chunks_written, out.skipped, out.unchecked) == (0, 2, 1)


async def test_an_unproven_plain_digest_is_counted_as_skipped(wired):
    from server.memory.api.models_evidence_transfer import EvidenceDigest, MemoryImportEvidenceInput
    from server.memory.app.evidence_transfer import handle_memory_import_evidence

    ch, hits = wired
    output = await handle_memory_import_evidence(
        MemoryImportEvidenceInput(
            org="acme",
            namespace="ns",
            agent="a",
            digests=[
                EvidenceDigest(session_id="missing", summary_text="A plain but unproven passage")
            ],
        )
    )
    assert (output.digests_written, output.skipped) == (0, 1)
    assert not ch.inserts and not hits


def _proof(session_id: str, text: str) -> dict[str, Any]:
    """The live source row of a session's digest of `text`, as `seed_summary_sources`
    takes it."""
    return {
        "org": "acme",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": session_id,
        "summary_text": text,
    }


@pytest.fixture
def target(wired, monkeypatch: pytest.MonkeyPatch) -> tuple[_Target, Embedder]:
    """`wired` over a target whose writer deleted DELETED, and the embedder, which keeps
    the texts it was sent. Sessions s1 and s2 hold the complete source proof of a digest
    each; the text of s2's holds DELETED."""
    from server import embedding
    from server.memory.app import evidence_transfer as mod
    from tests.unit.memory_store import seed_summary_sources

    seed_summary_sources(monkeypatch, [_proof("s1", "a parade happened"), _proof("s2", QUOTED)])
    ch, embedder = _Target(DELETED), Embedder()
    monkeypatch.setattr(mod, "get_client", lambda: ch)
    monkeypatch.setattr(embedding, "get_embedder", lambda: embedder)
    return ch, embedder


def _chunk(session_id: str, index: int, content: str, key: str = "", **more: Any) -> EvidenceChunk:
    return EvidenceChunk(
        session_id=session_id,
        chunk_index=index,
        content=content,
        memory_keys=[key] if key else [],
        **more,
    )


def _digest(session_id: str, text: str) -> EvidenceDigest:
    """A digest of one fact, with the source key `seed_summary_sources` gives a session."""
    return EvidenceDigest(
        session_id=session_id,
        summary_text=text,
        key_facts=[text],
        derived_from=[f"source:{session_id}"],
    )


async def _import(
    chunks: list[EvidenceChunk] | None = None, digests: list[EvidenceDigest] | None = None
) -> MemoryImportEvidenceOutput:
    from server.memory.app.evidence_transfer import handle_memory_import_evidence

    return await handle_memory_import_evidence(
        MemoryImportEvidenceInput(
            org="acme", namespace="ns", agent="a", chunks=chunks or [], digests=digests or []
        )
    )


@pytest.mark.deleted_value_check
async def test_a_chunk_that_holds_a_deleted_text_is_left_out_and_the_rest_are_written(
    target: tuple[_Target, Embedder], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when one chunk that holds a text deleted at the target fails the call, is
    embedded, gets a row or a link, is missing from `skipped` or is not named in
    `forgotten_chunks` and in the log by its session and index, when it is named among
    the digests, when the log holds its text, and when a chunk beside it, of its session
    or of another, is not written whole with its vector and its link."""
    from server.memory.app.chunk_links import SOURCES_TABLE

    ch, embedder = target
    with caplog.at_level(logging.INFO, logger="server.memory.app.evidence_transfer"):
        out = await _import(
            chunks=[
                _chunk("s1", 0, "the parade was fun", "user_parade"),
                _chunk("s1", 1, QUOTED, "user_phrase"),
                _chunk("s2", 0, "another session entirely", "user_other"),
            ]
        )
    assert [record.getMessage() for record in caplog.records] == [
        "memory.import_evidence: 1 chunks refused by a previous deletion left out for "
        "acme/ns: ['s1:1']"
    ]
    assert out.model_dump() == {
        "chunks_written": 2,
        "links_written": 2,
        "digests_written": 0,
        "embedding_model": "fake-embed",
        "embedding_dim": 3,
        "edited": [],
        "skipped": 1,
        "unchecked": 0,
        "forgotten_chunks": ["s1:1"],
        "forgotten_digests": [],
    }
    assert embedder.seen == ["the parade was fun", "another session entirely"]
    rows = ch.inserts["loom.memory_chunks"]
    assert [(r["session_id"], r["chunk_index"]) for r in rows] == [("s1", 0), ("s2", 0)]
    assert rows[0] == {
        "org": "acme",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "import_user_id": "",
        "session_id": "s1",
        "chunk_index": 0,
        "content_sha256": hashlib.sha256(b"the parade was fun").hexdigest(),
        "content": "the parade was fun",
        "embedding": VECTOR,
        "embedding_model": "fake-embed",
        "embedding_dim": 3,
        "parent_memory_key": "user_parade",
        "line_start": 0,
        "line_end": 0,
        "source_url": "okf:import",
        "source_class": "imported",
        "created_at": rows[0]["created_at"],
        "tombstoned_at": None,
        "label_set_id": 0,
        "reach_removed": [],
    }
    assert ch.stored(SOURCES_TABLE, "memory_key") == ["user_parade", "user_other"]


class _DeletedInTarget(_Target):
    """A target whose writer deleted each of `values` in `ns` itself: a policy read that
    binds the derived shadow's name alone finds none. Keeps each name a policy read binds."""

    def __init__(self, *values: Any) -> None:
        super().__init__(*values)
        self.names: set[str] = set()

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        names = (params or {}).get("names")
        if "memory_refusals" in sql and names is not None:
            self.names.update(names)
            if "ns" not in names:
                return []
        return await super().query_all(sql, params)


def _labelled_into(
    ch: _DeletedInTarget, monkeypatch: pytest.MonkeyPatch, embedder: Embedder
) -> None:
    """The import's chunks take a label that stores them in the derived shadow, into `ch`."""
    from server import embedding
    from server.memory.app import evidence_transfer as mod
    from server.memory.app import labels
    from server.memory.domain.labels import LabelSet

    vault = LabelSet(("vault#0",), (), "bot", "service_account")

    async def labelled(input: Any, chunks: Any, user: str | None) -> Any:
        return vault, user

    async def recorded(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(mod, "get_client", lambda: ch)
    monkeypatch.setattr(mod, "_chunk_label", labelled)
    monkeypatch.setattr(labels, "record_write", recorded)
    monkeypatch.setattr(embedding, "get_embedder", lambda: embedder)


@pytest.mark.deleted_value_check
async def test_a_chunk_a_label_stores_in_the_shadow_is_refused_by_a_deletion_in_the_target(
    wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a chunk stored in the derived shadow is checked against the shadow's
    refusals alone: a text its writer deleted in the target would be stored again, through
    a run that exported it before the deletion, for the readers of its label. The policy
    of both names is read before the embedder."""
    ch, embedder = _DeletedInTarget(DELETED), Embedder()
    _labelled_into(ch, monkeypatch, embedder)
    out = await _import(
        chunks=[
            _chunk("s1", 0, "the parade was fun", "user_parade"),
            _chunk("s1", 1, QUOTED, "user_phrase"),
        ]
    )
    assert (out.chunks_written, out.skipped, out.forgotten_chunks) == (1, 1, ["s1:1"])
    assert embedder.seen == ["the parade was fun"]
    stored = ch.inserts["loom.memory_chunks"]
    assert [(r["namespace"], r["chunk_index"]) for r in stored] == [("ns~derived", 0)]
    assert ch.names == {"ns", "ns~derived"}


@pytest.mark.deleted_value_check
async def test_a_deletion_in_the_target_that_lands_after_the_split_fails_a_shadow_insert(
    wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the insert's fence checks a chunk stored in the derived shadow against
    the shadow's refusals alone: a text deleted in the target while the call embedded is
    seen only by the fence, which would store it for the readers of its label."""
    ch, embedder = _DeletedInTarget(), Embedder()
    _labelled_into(ch, monkeypatch, embedder)
    later = "a fact deleted while the call ran"

    async def embed_then_delete(texts: list[str]) -> list[list[float]]:
        ch.holding("namespace", "", later)
        return [list(VECTOR) for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_then_delete)
    with pytest.raises(ValidationError) as refused:
        await _import(chunks=[_chunk("s1", 0, f"Note: {later}", "user_note")])
    assert refused.value.extra == {"reason": "forgotten"}
    assert not ch.inserts


@pytest.mark.deleted_value_check
@pytest.mark.parametrize(
    "holds",
    [{"content": QUOTED}, {"content": "a plain note", "source_url": DELETED}],
    ids=["content", "source_url"],
)
async def test_a_call_whose_only_chunk_is_refused_answers_and_writes_nothing(
    target: tuple[_Target, Embedder], holds: dict[str, str]
) -> None:
    """Fails when a call of one refused chunk raises, embeds or inserts anything, or
    when the split reads less of a chunk than the insert's fence does: the fence reads
    the chunk's `source_url` too and would refuse the call for it."""
    ch, embedder = target
    out = await _import(chunks=[_chunk("s1", 0, holds.pop("content"), "user_phrase", **holds)])
    assert (out.chunks_written, out.links_written, out.skipped) == (0, 0, 1)
    assert (out.forgotten_chunks, out.forgotten_digests) == (["s1:0"], [])
    assert not ch.inserts and embedder.seen == []


@pytest.mark.deleted_value_check
async def test_a_blacklisted_chunk_beside_a_refused_one_are_both_dropped_and_counted_apart(
    wired: tuple[ImportCH, list[str]], target: tuple[_Target, Embedder]
) -> None:
    """Fails when a blacklisted chunk is counted as refused by a deletion, when either
    is written or embedded, or when the plain chunk beside them is not written."""
    _, hits = wired
    ch, embedder = target
    out = await _import(
        chunks=[
            _chunk("s1", 0, f"my key is {SECRET}", "user_key"),
            _chunk("s1", 1, QUOTED, "user_phrase"),
            _chunk("s1", 2, "the parade was fun", "user_parade"),
        ]
    )
    assert (out.chunks_written, out.skipped, out.unchecked) == (1, 2, 0)
    assert out.forgotten_chunks == ["s1:1"]
    assert ch.stored("loom.memory_chunks", "content") == ["the parade was fun"]
    assert embedder.seen == ["the parade was fun"] and hits == ["p-1"]


@pytest.mark.deleted_value_check
async def test_a_chunk_beside_a_refused_one_keeps_the_hold_for_a_key_they_share(
    target: tuple[_Target, Embedder],
) -> None:
    """Fails when the refused chunk is left out before the session's chunks are read
    joined: the chunk that ends with the head of a key, whose tail the refused chunk
    holds, would then go to the embedder and be written with a vector."""
    ch, embedder = target
    head = "the staging account uses " + AWS_KEY_ID[:10]
    tail = AWS_KEY_ID[10:] + f" for uploads. {DELETED}"
    out = await _import(chunks=[_chunk("s1", 0, head), _chunk("s1", 1, tail)])
    assert (out.chunks_written, out.skipped, out.forgotten_chunks) == (1, 1, ["s1:1"])
    assert embedder.seen == [] and out.embedding_dim == 0
    written = ch.inserts["loom.memory_chunks"]
    assert [(r["content"], r["embedding"], r["embedding_dim"]) for r in written] == [(head, [], 0)]


@pytest.mark.deleted_value_check
async def test_a_chunk_between_two_refused_ones_keeps_the_hold_for_a_key_it_shares(
    target: tuple[_Target, Embedder],
) -> None:
    """Fails when two refused chunks of a session, left out in one step, take with them
    the hold of the chunk between them: it ends with the head of a key whose tail the
    chunk after it holds, and read without that chunk it is plain."""
    ch, embedder = target
    head = "the staging account uses " + AWS_KEY_ID[:10]
    tail = AWS_KEY_ID[10:] + f" for uploads. {DELETED}"
    chunks = [_chunk("s1", 0, QUOTED), _chunk("s1", 1, head), _chunk("s1", 2, tail)]
    out = await _import(chunks=chunks)
    assert (out.chunks_written, out.skipped, out.forgotten_chunks) == (1, 2, ["s1:0", "s1:2"])
    assert embedder.seen == [] and out.embedding_dim == 0
    written = ch.inserts["loom.memory_chunks"]
    assert [(r["content"], r["embedding"], r["embedding_dim"]) for r in written] == [(head, [], 0)]


@pytest.mark.deleted_value_check
async def test_a_chunk_beside_a_blacklisted_one_keeps_the_hold_for_a_key_they_share(
    wired: tuple[ImportCH, list[str]], target: tuple[_Target, Embedder]
) -> None:
    """Fails when the blacklisted chunk is dropped before the session's chunks are read
    joined: the chunk that ends with the head of a key, whose tail the blacklisted chunk
    holds, would then go to the embedder and be written with a vector."""
    _, hits = wired
    ch, embedder = target
    head = "the staging account uses " + AWS_KEY_ID[:10]
    tail = AWS_KEY_ID[10:] + f" for uploads, and my key is {SECRET}"
    out = await _import(chunks=[_chunk("s1", 0, head), _chunk("s1", 1, tail)])
    assert (out.chunks_written, out.skipped, out.forgotten_chunks) == (1, 1, [])
    assert embedder.seen == [] and out.embedding_dim == 0 and hits == ["p-1"]
    written = ch.inserts["loom.memory_chunks"]
    assert [(r["content"], r["embedding"], r["embedding_dim"]) for r in written] == [(head, [], 0)]


@pytest.mark.deleted_value_check
@pytest.mark.parametrize(
    ("dropped", "forgotten"),
    [(f"my key is {SECRET}", []), (QUOTED, ["s1:1"])],
    ids=["blacklisted", "refused by a deletion"],
)
async def test_a_chunk_dropped_at_an_index_another_text_holds_leaves_the_others_held(
    target: tuple[_Target, Embedder], dropped: str, forgotten: list[str]
) -> None:
    """Fails when the hold is read only before the drop. Index 1 of the session holds
    two texts, so that read takes the session in pairs and joins no pair whose texts do
    not overlap: the chunk with the head of a key and the chunk with its tail would
    each go to the embedder with half of it. Without the dropped chunk the two are one
    text and both are held."""
    ch, embedder = target
    head = "the staging account uses " + AWS_KEY_ID[:10]
    tail = AWS_KEY_ID[10:] + " for uploads"
    out = await _import(
        chunks=[_chunk("s1", 0, head), _chunk("s1", 1, tail), _chunk("s1", 1, dropped)]
    )
    assert (out.chunks_written, out.skipped, out.forgotten_chunks) == (2, 1, forgotten)
    assert embedder.seen == [] and out.embedding_dim == 0
    written = ch.inserts["loom.memory_chunks"]
    assert [(r["content"], r["embedding"], r["embedding_dim"]) for r in written] == [
        (head, [], 0),
        (tail, [], 0),
    ]


@pytest.mark.deleted_value_check
@pytest.mark.parametrize("sent", ["chunk", "digest without source proof"])
async def test_an_unfinished_erasure_fails_the_call_before_anything_is_embedded(
    target: tuple[_Target, Embedder], sent: str
) -> None:
    """Fails when an erasure that may reach the call is answered per item, as a deletion
    is, or lets an item reach the embedder: the call fails whole and is sent again. A
    call whose digests all lack source proof fails too: the insert reads no policy for
    them, so the split is where the erasure is seen."""
    ch, embedder = target
    ch.erasures.append(("namespace", "ns"))
    with pytest.raises(ErasureUnfinished):
        if sent == "chunk":
            await _import(chunks=[_chunk("s1", 0, "the parade was fun", "user_parade")])
        else:
            await _import(digests=[_digest("unproven", "a plain passage")])
    assert not ch.inserts and embedder.seen == []


@pytest.mark.deleted_value_check
async def test_a_deletion_that_lands_after_the_split_fails_the_call_at_the_insert(
    target: tuple[_Target, Embedder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the handler answers a call whose insert the fence refused, or writes a
    link for a chunk that got no row: the split only says which chunks to leave out, and
    the insert's fence decides what is written."""
    ch, embedder = target
    later = "a fact deleted while the call ran"

    async def embed_then_delete(texts: list[str]) -> list[list[float]]:
        ch.holding("namespace", "", later)
        return [list(VECTOR) for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_then_delete)
    with pytest.raises(ValidationError) as refused:
        await _import(chunks=[_chunk("s1", 0, f"Note: {later}", "user_note")])
    assert refused.value.extra == {"reason": "forgotten"}
    assert not ch.inserts


@pytest.mark.deleted_value_check
async def test_a_digest_that_holds_a_deleted_text_is_left_out_and_the_rest_are_written(
    target: tuple[_Target, Embedder],
) -> None:
    """Fails when a digest with complete source proof whose text a previous deletion
    refuses fails the call, as the insert's check of the proven digests does, when a
    digest that holds such a text, proven or not, is embedded, written, missing from
    `skipped` or not named in `forgotten_digests` by its session, when it is named among
    the chunks, or when the digest beside them is not written whole, with the vector it
    got after its row was built."""
    ch, embedder = target
    out = await _import(
        digests=[
            _digest("s1", "a parade happened"),
            _digest("s2", QUOTED),
            _digest("unproven", f"Note: {DELETED}"),
        ]
    )
    assert (out.digests_written, out.skipped) == (1, 2)
    assert (out.forgotten_chunks, out.forgotten_digests) == ([], ["s2", "unproven"])
    assert embedder.seen == ["a parade happened"]
    (row,) = ch.inserts["loom.session_summaries"]
    assert row == {
        "org": "acme",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "s1",
        "run_id": "-",
        "summary_text": "a parade happened",
        "summary_embedding": VECTOR,
        "embedding_model": "fake-embed",
        "embedding_dim": 3,
        "key_facts": ["a parade happened"],
        "derived_from": ["source:s1"],
        "valid_at": None,
        "created_at": row["created_at"],
        "tombstoned_at": None,
        "version": row["version"],
    }
    assert row["created_at"] is not None and row["version"] > 0


async def test_pinned_token_stamps_imported_chunks_and_digests_under_pinned_user(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.memory.app.evidence_transfer import handle_memory_import_evidence
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates
    from tests.unit.memory_store import seed_summary_sources

    ch, _ = wired
    seed_summary_sources(monkeypatch, [{**_proof("s1", "a parade happened"), "user_id": "u1"}])
    auth = AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("ns",),
        roles=("writer",),
        is_service_account=True,
        read_user_id="u1",
    )
    body = MemoryImportEvidenceInput(
        org="acme",
        namespace="ns",
        agent="a",
        chunks=[_chunk("s1", 0, "the parade was fun", "user_parade", user_id="other")],
        digests=[_digest("s1", "a parade happened").model_copy(update={"user_id": "other"})],
    )
    set_current_auth(auth)
    try:
        admitted = gates.read_scope(OPERATIONS_BY_NAME["memory.import_evidence"], auth, body)
        out = await handle_memory_import_evidence(admitted)
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)

    assert (out.chunks_written, out.digests_written, out.skipped) == (1, 1, 0)
    assert [r["user_id"] for r in ch.inserts["loom.memory_chunks"]] == ["u1"]
    assert [r["user_id"] for r in ch.inserts["loom.session_summaries"]] == ["u1"]


async def test_pinned_token_digest_proof_does_not_read_other_users_rows(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.memory.app.evidence_transfer import handle_memory_import_evidence
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates
    from tests.unit.memory_store import seed_summary_sources

    ch, _ = wired
    seed_summary_sources(
        monkeypatch,
        [
            {**_proof("s1", "a parade happened"), "user_id": "u2"},
            {**_proof("s2", "team note happened"), "user_id": "-"},
        ],
    )
    auth = AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("ns",),
        roles=("writer",),
        is_service_account=True,
        read_user_id="u1",
    )
    body = MemoryImportEvidenceInput(
        org="acme",
        namespace="ns",
        agent="a",
        digests=[_digest("s1", "a parade happened").model_copy(update={"user_id": "u2"})],
    )
    set_current_auth(auth)
    try:
        admitted = gates.read_scope(OPERATIONS_BY_NAME["memory.import_evidence"], auth, body)
        out = await handle_memory_import_evidence(admitted)
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)

    assert (out.digests_written, out.skipped) == (0, 1)
    assert "loom.session_summaries" not in ch.inserts
