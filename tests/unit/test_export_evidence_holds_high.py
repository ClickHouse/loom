"""memory.export_evidence leaves out the raw chunks and digests behind a key with any
version labelled 'high', those whose text reads as high, and chunks written without a
vector: raw text has no sensitivity column, and a bundle reaches a wider audience than the
namespace's grants."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import context
from server.core.errors import CursorInvalidError
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import chunk_links, evidence_transfer
from server.observability import audit

_KEY = "sk-proj-" + "a" * 40


class _CH:
    def __init__(self, digests):
        self.digests = digests

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "session_summaries" in sql:
            return self.digests
        # The chunks the caller admits at the page's positions (`_links_of`).
        if "AS sha" in sql:
            return []

        return [
            {
                "namespace": "n",
                "session_id": "s",
                "import_user_id": "",
                "chunk_index": 0,
                "content": "plain talk",
                "embedding_dim": 2,
            },
            {
                "namespace": "n",
                "session_id": "s",
                "import_user_id": "",
                "chunk_index": 1,
                "content": "about the vault",
                "embedding_dim": 2,
            },
            {
                "namespace": "n",
                "session_id": "s",
                "import_user_id": "",
                "chunk_index": 2,
                "content": f"the key is {_KEY}",
                "embedding_dim": 2,
            },
            {
                "namespace": "n",
                "session_id": "s",
                "import_user_id": "",
                "chunk_index": 3,
                "content": "plain words",
                "embedding_dim": 0,
            },
        ]


@pytest.fixture
def evidence(
    monkeypatch: pytest.MonkeyPatch, no_blacklisted_values: None, every_row_read: None
) -> list[list[dict[str, Any]]]:
    async def _links(_ch: Any, **_k: Any) -> dict[tuple[str, str, int, str, str], list[str]]:
        return {
            ("n", "s", 0, "", ""): ["k"],
            ("n", "s", 1, "", ""): ["vault"],
            ("n", "s", 2, "", ""): [],
            ("n", "s", 3, "", ""): [],
        }

    async def _marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        # `vault` had a high version; its current source is a plain fact.
        return memory_repo.EvidenceMarks({"vault"} & set(keys), set(keys))

    from tests.unit.memory_store import seed_summary_sources

    digests = [
        {
            "org": "o",
            "namespace": "n",
            "session_id": "s1",
            "summary_text": "a plain day",
            "derived_from": ["k"],
        },
        {
            "org": "o",
            "namespace": "n",
            "session_id": "s2",
            "summary_text": "plain",
            "derived_from": ["vault"],
        },
        {
            "org": "o",
            "namespace": "n",
            "session_id": "s3",
            "summary_text": f"the key is {_KEY}",
            "derived_from": ["credential"],
        },
    ]
    seed_summary_sources(monkeypatch, digests)
    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH(digests))
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", _links)
    monkeypatch.setattr(memory_repo, "evidence_marks", _marks)
    audits: list[list[dict[str, Any]]] = []

    async def _emit_many(_event: str, **kw: Any) -> None:
        audits.append(kw["subjects"])

    monkeypatch.setattr(audit, "emit_many", _emit_many)
    return audits


def _input(kind: str, **over: Any) -> MemoryExportEvidenceInput:
    return MemoryExportEvidenceInput(org="o", namespace="n", kind=kind, **over)


@pytest.mark.asyncio
async def test_chunks_behind_a_high_key_holding_a_credential_or_unembedded_stay_home(
    evidence,
) -> None:
    # chunk 2 has a vector, so only its text holds it; chunk 3 is plain but has no vector
    out = await evidence_transfer.handle_memory_export_evidence(_input("chunks"))
    assert [c.chunk_index for c in out.chunks] == [0]
    assert out.held_high == 3
    every = await evidence_transfer.handle_memory_export_evidence(
        _input("chunks", include_high=True)
    )
    assert [c.chunk_index for c in every.chunks] == [0, 1, 2, 3] and every.held_high == 0
    # released on request, and audited as key reads of a high row are
    assert evidence == [
        [
            {"kind": "chunks", "session_id": "s", "chunk_index": 1, "memory_keys": ["vault"]},
            {"kind": "chunks", "session_id": "s", "chunk_index": 2, "memory_keys": []},
            {"kind": "chunks", "session_id": "s", "chunk_index": 3, "memory_keys": []},
        ]
    ]


@pytest.mark.asyncio
async def test_digests_behind_a_high_key_or_holding_a_credential_stay_home(evidence) -> None:
    out = await evidence_transfer.handle_memory_export_evidence(_input("digests"))
    assert [d.session_id for d in out.digests] == ["s1"]
    assert out.held_high == 1


@pytest.mark.asyncio
async def test_include_high_releases_held_digests_and_audits_each(evidence) -> None:
    out = await evidence_transfer.handle_memory_export_evidence(
        _input("digests", include_high=True)
    )
    assert [d.session_id for d in out.digests] == ["s1", "s2"] and out.held_high == 0
    assert evidence == [
        [
            {"kind": "digests", "session_id": "s2", "memory_keys": ["vault"]},
        ]
    ]


def _stored_chunk(index: int) -> dict[str, Any]:
    content = f"plain words {index}"
    return {
        "namespace": "n",
        "session_id": "s",
        "import_user_id": "",
        "chunk_index": index,
        "content": content,
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "embedding_dim": 2,
    }


class _Paged:
    """The chunks of session `s` in index order, read past a cursor's index."""

    def __init__(self, stored: list[dict[str, Any]]) -> None:
        self.stored = stored

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "AS sha" in sql:
            return []
        after = params.get("c_idx", -1)
        return [c for c in self.stored if c["chunk_index"] > after][: params["lim"]]


def _opened(cursor: str) -> str:
    """A cursor read as a client reads an unsealed one."""
    return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8", "replace")


@pytest.mark.asyncio
async def test_a_chunk_cursor_stands_at_a_served_chunk_and_tells_nothing_of_it(
    evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page's cursor stands at a chunk held back as high, or holds a chunk's
    address readable: without `include_high` a client reads the held chunk's hash and
    place, which only an audited release may serve. Chunk 1 is linked to a key with a high
    version; each page holds one chunk served, and counts the chunk it read past."""
    stored = [_stored_chunk(i) for i in range(4)]
    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _Paged(stored))
    pages, cursor = [], ""
    for _ in range(len(stored) + 1):
        out = await evidence_transfer.handle_memory_export_evidence(
            _input("chunks", limit=1, cursor=cursor)
        )
        pages.append(([c.chunk_index for c in out.chunks], out.held_high, out.has_more))
        opened = _opened(out.next_cursor)
        assert not any(c["content_sha256"] in opened for c in stored)
        assert '"s"' not in opened
        cursor = out.next_cursor
        if not cursor:
            break
    assert pages == [([0], 0, True), ([2], 1, True), ([3], 0, False)]


@pytest.mark.asyncio
async def test_a_chunk_cursor_reads_back_only_under_the_filters_it_was_issued_for(
    evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a chunk cursor opens under other filters than its page's or for another
    caller, or a cursor any client can write (a chunk's address in the clear) places a
    page."""
    stored = [_stored_chunk(i) for i in range(4)]
    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _Paged(stored))
    first = await evidence_transfer.handle_memory_export_evidence(_input("chunks", limit=1))
    assert first.next_cursor
    same = await evidence_transfer.handle_memory_export_evidence(
        _input("chunks", limit=2, cursor=first.next_cursor)
    )
    assert [c.chunk_index for c in same.chunks] == [2, 3]
    written = json.dumps(["s", 0, "", stored[0]["content_sha256"], 0]).encode()
    plain = base64.urlsafe_b64encode(written).decode().rstrip("=")
    for cursor, over in (
        (first.next_cursor, {"include_high": True}),
        (first.next_cursor, {"session_id": "s"}),
        (first.next_cursor, {"include_per_item": False}),
        (plain, {}),
    ):
        with pytest.raises(CursorInvalidError):
            await evidence_transfer.handle_memory_export_evidence(
                _input("chunks", limit=1, cursor=cursor, **over)
            )
    monkeypatch.setattr(context, "caller_in", lambda org: "another-caller")
    with pytest.raises(CursorInvalidError):
        await evidence_transfer.handle_memory_export_evidence(
            _input("chunks", limit=1, cursor=first.next_cursor)
        )
