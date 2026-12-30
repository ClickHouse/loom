"""A labelled memory.import_evidence as real SQL on clickhouse-local: the chunk a label
stores in the derived shadow, with its link to a memory key beside it there, is exported
again with that link, and a user erasure of the key's writer, whose row the target holds,
deletes the chunk stored with no user and its link, as the erasure census counts them. A
capture's chunk a label stores in the shadow with no user is the same row, and follows the
same predicates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.erasure.store import census, steps_graph
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.predicates import USER_CHUNKS
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    MemoryExportEvidenceInput,
    MemoryImportEvidenceInput,
)
from server.memory.app import evidence_transfer as transfer
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.evidence_import_world import ImportCH
from tests.unit.evidence_import_world import wired as wired  # the fixture

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SHADOW = "acme", "ns", "ns~derived"
VAULT = LabelSet(("vault#0",), (), "bot", "service_account")
TEXT = "the vault opens at the north door"


async def _labelled(input: Any, chunks: Any, user: str | None) -> Any:
    return VAULT, user


async def _stored_set(*_a: Any, **_k: Any) -> None:
    return None


@pytest.fixture
async def stored(
    tmp_path: Path, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> KeptCH:
    """The rows a labelled import of one chunk with no user writes, linked to `vault_door`,
    in clickhouse-local beside u1's row of `vault_door` in the target."""
    writes, _ = wired
    monkeypatch.setattr(transfer, "_chunk_label", _labelled)
    monkeypatch.setattr(labels, "record_write", _stored_set)
    chunk = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    body = MemoryImportEvidenceInput(org=ORG, namespace=NS, agent="a", chunks=[chunk])
    out = await transfer.handle_memory_import_evidence(body)
    assert (out.chunks_written, out.links_written) == (1, 1)
    ch = KeptCH(
        tmp_path,
        ddl_less_vector_codec("memory_chunks"),
        ddl("memory_chunk_sources"),
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, memory_key, version)"
        f" VALUES ('{ORG}', '{NS}', 'a', 'u1', 'vault_door', 1)",
    )
    for table, rows in writes.inserts.items():
        await ch.insert(table, rows)
    found = await ch.query_all("SELECT namespace, user_id FROM loom.memory_chunks FINAL")
    assert [(r["namespace"], r["user_id"]) for r in found] == [(SHADOW, "-")]
    return ch


async def test_a_labelled_chunk_is_exported_again_with_its_link_from_the_shadow(
    stored: KeptCH, every_row_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-export reads a chunk's links in the target alone: the labelled
    chunk, whose link is stored beside it in the shadow, would be served linked to no key,
    and its hold judged by its parent key alone."""

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == [NS]
        return LabelScope(targets=(NS,), shadows={SHADOW: (VAULT.label_set_id,)}, org=ORG)

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(), set(keys))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(transfer, "get_client", lambda: stored)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    page = await transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org=ORG, namespace=NS, session_id="s1")
    )
    assert [(c.content, c.memory_keys) for c in page.chunks] == [(TEXT, ["vault_door"])]


async def test_a_user_erasure_deletes_the_shadow_chunk_of_a_key_the_target_holds(
    stored: KeptCH,
) -> None:
    """Fails when the chunk with no user, stored in the shadow, or its link there is
    matched under the shadow's name alone: u1's row of the key lies in the target, so an
    erasure of u1 would leave both and its census would not count them."""
    (links,) = [s for s in census._CENSUS if s.table == "loom.memory_chunk_sources"]
    assert links.user_pred is not None
    counts = {
        "loom.memory_chunks": USER_CHUNKS,
        "loom.memory_chunk_sources": links.user_pred,
    }

    async def left(uid: str) -> dict[str, int]:
        return {
            table: int(
                (
                    await stored.query_one(
                        f"SELECT count() AS n FROM {table} FINAL"
                        f" WHERE org = {{org:String}} AND {pred}",
                        {"org": ORG, "uid": uid},
                    )
                )["n"]
            )
            for table, pred in counts.items()
        }

    assert await left("u1") == {"loom.memory_chunks": 1, "loom.memory_chunk_sources": 1}
    assert await left("u2") == {"loom.memory_chunks": 0, "loom.memory_chunk_sources": 0}
    assert await memory_steps.delete_memory_chunks_by_user(ORG, "u1", ch=stored) == 1
    assert await steps_graph.delete_source_links_by_user(ORG, "u1", ch=stored) == 1
    assert await left("u1") == {"loom.memory_chunks": 0, "loom.memory_chunk_sources": 0}
