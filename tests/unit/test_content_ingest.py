"""An ingest run's shard write (server/knowledge/app/content_ingest.py), with no store: a run's
cut as blocks or as chunks, each with its mark; the originals its row serves read from the
namespace's store, one it no longer holds left out; one write of the row over the version
the run read, with its cut and the rows it carries, its originals read once the write's
checks passed; and a hidden-text recheck's write of the live version's segments, each
marked by the passages the recheck found."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import content_documents, content_ingest
from server.knowledge.app.content_documents import Text
from server.knowledge.domain import segments
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.extract.artifact import Locator
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import VISIBLE, ChunkMark, HiddenSpan
from server.knowledge.store import blobs, shard_segments
from server.knowledge.store.pg_documents import HeadMoved

HIDDEN = ChunkMark("display_none", "a" * 64, 1)
BLOCKS = [
    StructuralChunk(0, "Guide", ("b0",), "heading", ("Guide",), Locator()),
    StructuralChunk(1, "Hidden words.", ("b1",), "paragraph", ("Guide",), Locator()),
]
CHUNKS = [Chunk(idx=0, text="Ana: hello", char_start=0)]
ROW = {"org": "acme", "namespace": "team", "source_uri": "upload://guide.html"}


def test_an_extractions_cut_goes_as_blocks_and_a_transcripts_as_chunks() -> None:
    assert content_ingest.text_of(BLOCKS, [VISIBLE, HIDDEN]) == Text(
        blocks=BLOCKS, marks=[VISIBLE, HIDDEN]
    )
    assert content_ingest.text_of(CHUNKS, [VISIBLE]) == Text(chunks=CHUNKS, marks=[VISIBLE])
    with pytest.raises(ValueError):
        content_ingest.text_of([*BLOCKS, *CHUNKS], [VISIBLE] * 3)


@pytest.fixture
def _store(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespace's store: it holds `file` and `artifact`; the shas read, in order."""
    held = {"file": b"<html>", "artifact": b"{}"}
    read: list[str] = []

    async def locate(org: str, namespace: str, sha: str) -> blobs.Stored | None:
        assert (org, namespace) == ("acme", "team")
        return blobs.Stored(len(held[sha]), f"at/{sha}") if sha in held else None

    async def fetch(org: str, namespace: str, sha: str, *, stored: blobs.Stored) -> bytes:
        read.append(sha)
        return held[sha]

    monkeypatch.setattr(blobs, "locate", locate)
    monkeypatch.setattr(blobs, "read", fetch)
    return read


@pytest.mark.parametrize(
    ("named", "found"),
    [
        ({"blob_path": "file", "artifact_sha256": "artifact"}, [b"<html>", b"{}"]),
        # A screened text serves no original; a synced document stores no artifact.
        ({"blob_path": "", "artifact_sha256": "artifact"}, [b"{}"]),
        ({"blob_path": "file", "artifact_sha256": ""}, [b"<html>"]),
        ({"blob_path": "file", "artifact_sha256": "file"}, [b"<html>"]),
        # Bytes the store no longer holds: main's row names them all the same.
        ({"blob_path": "gone", "artifact_sha256": "artifact"}, [b"{}"]),
    ],
)
async def test_the_originals_a_row_serves_are_read_from_its_namespaces_store(
    _store: list[str], named: dict[str, str], found: list[bytes]
) -> None:
    assert await content_ingest.originals({**ROW, **named}) == found


async def test_a_publish_writes_the_row_with_its_cut_and_carried_rows_reading_originals_late(
    monkeypatch: pytest.MonkeyPatch, _store: list[str]
) -> None:
    """The originals go as a reader `insert_one` calls once its checks passed: a publish
    they refuse reads no upload from the store."""
    sent: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def insert_one(row: dict[str, Any], **kw: Any) -> None:
        sent.append((row, kw))

    monkeypatch.setattr(content_documents, "insert_one", insert_one)
    row = {**ROW, "blob_path": "file", "artifact_sha256": "artifact"}
    admission = DocumentAdmission("acme", "team", frozenset({(ROW["source_uri"], "sha")}))
    carried = {"knowledge_held_items": [{"match_hmac": "h"}]}
    await content_ingest.publish(
        row, over=7, admission=admission, chunks=BLOCKS, marks=[VISIBLE, HIDDEN], carried=carried
    )
    assert sent == [
        (
            row,
            {
                "admission": admission,
                "over": 7,
                "text": Text(blocks=BLOCKS, marks=[VISIBLE, HIDDEN]),
                "carried": carried,
                "originals_of": content_ingest.originals,
            },
        )
    ]
    assert _store == []


LIVE = "Shown words.\nHidden words."
SHA = "b" * 64
SPAN = HiddenSpan(SHA, "display_none", "p", 13, 26)


@pytest.fixture
def _recheck(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    """The shard holds version 7 of the guide, cut in two chunks; the versions read and the
    writes sent."""
    stored = segments.of_chunks(
        LIVE, [Chunk(0, "Shown words.", char_start=0), Chunk(1, "Hidden words.", char_start=13)]
    )
    read: list[Any] = []
    sent: list[Any] = []

    async def versions_at(
        org: str, namespace: str, at: dict[str, tuple[int, bool]]
    ) -> dict[str, shard_segments.Version]:
        read.append((org, namespace, at))
        uri = ROW["source_uri"]
        return (
            {uri: shard_segments.Version(stored, DocumentKey(bytes(32)))}
            if at[uri] == (7, False)
            else {}
        )

    async def insert_one(row: dict[str, Any], **kw: Any) -> None:
        sent.append((row, kw))

    monkeypatch.setattr(shard_segments, "versions_at", versions_at)
    monkeypatch.setattr(content_documents, "insert_one", insert_one)
    return read, sent


@pytest.mark.parametrize(
    ("visible", "second"),
    [((), ChunkMark("display_none", SHA, 1)), ({SHA}, ChunkMark("display_none", SHA, 0))],
)
async def test_a_recheck_writes_the_live_versions_segments_marked_by_the_passages_found(
    _recheck: tuple[list[Any], list[Any]], visible: set[str], second: ChunkMark
) -> None:
    """A passage a person shows to agents marks its chunk without hiding it."""
    read, sent = _recheck
    row = {**ROW, "content": LIVE}
    admission = DocumentAdmission("acme", "team", frozenset({(ROW["source_uri"], "sha")}))
    await content_ingest.recheck(row, over=7, admission=admission, spans=[SPAN], visible=visible)
    assert read == [("acme", "team", {ROW["source_uri"]: (7, False)})]
    ((written, kw),) = sent
    assert written == row
    assert kw["over"] == 7 and kw["originals_of"] is content_ingest.originals
    text = kw["text"]
    assert [segments.window_text(text.segments, i) for i in range(2)] == [
        "Shown words.",
        "Hidden words.",
    ]
    assert list(text.marks) == [VISIBLE, second]


async def test_a_recheck_over_a_version_the_shard_does_not_hold_is_a_moved_head(
    _recheck: tuple[list[Any], list[Any]],
) -> None:
    admission = DocumentAdmission("acme", "team", frozenset())
    with pytest.raises(HeadMoved):
        await content_ingest.recheck(
            {**ROW, "content": LIVE}, over=6, admission=admission, spans=[SPAN], visible=()
        )
    assert _recheck[1] == []
