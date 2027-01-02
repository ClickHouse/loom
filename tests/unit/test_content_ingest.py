"""An ingest run's shard write (server/knowledge/app/content_ingest.py), with no store: a run's
cut as blocks or as chunks, each with its mark; the originals its row serves read from the
namespace's store, one it no longer holds left out; and one write of the row over the version
the run read, with its cut, its originals and the rows it carries."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import content_documents, content_ingest
from server.knowledge.app.content_documents import Text
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.extract.artifact import Locator
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import VISIBLE, ChunkMark
from server.knowledge.store import blobs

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


async def test_a_publish_writes_the_row_with_its_cut_originals_and_carried_rows(
    monkeypatch: pytest.MonkeyPatch, _store: list[str]
) -> None:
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
                "originals": [b"<html>", b"{}"],
            },
        )
    ]
