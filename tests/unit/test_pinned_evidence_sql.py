"""A restore under a user pin keeps its chunks and links through replacement and paging."""

from pathlib import Path
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.erasure.store import steps_graph
from server.identity.domain.read_scope import WHOLE_NAMESPACE, read_filters_bound
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    MemoryExportEvidenceInput,
    MemoryImportEvidenceInput,
)
from server.memory.app import evidence_transfer as transfer
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.evidence_import_world import ImportCH
from tests.unit.evidence_import_world import wired as wired

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


async def _restore(user: str, *, edited: bool = False) -> None:
    auth = AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("ns",),
        roles=("writer",),
        is_service_account=True,
        read_user_id=user,
    )
    body = MemoryImportEvidenceInput(
        org="acme",
        namespace="ns",
        agent="a",
        chunks=[
            EvidenceChunk(
                session_id="s",
                content="edited passage" if edited else "a shared passage",
                user_id="source",
                memory_keys=["common", "edit" if edited else f"key-{user}"],
            )
        ],
    )
    before = current_auth()
    with read_filters_bound(auth, WHOLE_NAMESPACE):
        set_current_auth(auth)
        try:
            admitted = gates.read_scope(OPERATIONS_BY_NAME["memory.import_evidence"], auth, body)
            out = await transfer.handle_memory_import_evidence(admitted)
            assert (out.chunks_written, out.links_written) == (1, 2)
        finally:
            set_current_auth(before)


async def test_identical_imports_keep_each_users_chunk_and_links(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes, _ = wired
    for user in ("alice", "bob", "alice"):
        await _restore(user)
    await _restore("alice", edited=True)
    ch = KeptCH(
        tmp_path,
        ddl_less_vector_codec("memory_chunks"),
        ddl("memory_chunk_sources"),
        ddl("memory"),
        ddl("memory_belief_sources"),
    )
    for table, rows in writes.inserts.items():
        await ch.insert(table, rows)
    stored = await ch.query_all("SELECT user_id FROM loom.memory_chunks FINAL ORDER BY user_id")
    assert [r["user_id"] for r in stored] == ["alice", "alice", "bob"]

    async def marks(*_args: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(), set())

    monkeypatch.setattr(transfer, "get_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    ask = MemoryExportEvidenceInput(org="acme", namespace="ns", session_id="s", limit=1)
    found: list[tuple[str, str, list[str]]] = []
    for more in (True, True, False):
        page = await transfer.handle_memory_export_evidence(ask)
        assert page.has_more is more
        assert bool(page.next_cursor) is more
        (c,) = page.chunks
        found.append((c.user_id, c.content, c.memory_keys))
        ask = ask.model_copy(update={"cursor": page.next_cursor})
    assert sorted(found) == [
        ("alice", "a shared passage", ["common", "key-alice"]),
        ("alice", "edited passage", ["common", "edit"]),
        ("bob", "a shared passage", ["common", "key-bob"]),
    ]
    # Neither user has a parent memory at this target. The links must still be erasable.
    assert await steps_graph.delete_source_links_by_user("acme", "alice", ch=ch) == 4
    left = await ch.query_all(
        "SELECT memory_key FROM loom.memory_chunk_sources FINAL ORDER BY memory_key"
    )
    assert [r["memory_key"] for r in left] == ["common", "key-bob"]
