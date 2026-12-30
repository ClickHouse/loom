"""A labelled memory.import_evidence as real SQL on clickhouse-local: the chunk a label
stores in the derived shadow, with its link to a memory key beside it there, is exported
again with that link, and two chunks imported at one session and index are each named with
their own links, while a key linked at their position holds both. A user erasure of a key's
writer deletes a chunk stored with no user, and its link, when the writer's row of the key
lies under the same target, in the target or the shadow, as the erasure census counts them;
the chunks of another target and of another user stay. A capture's chunk a label stores in
the shadow with no user is the same row, and follows the same predicates."""

from __future__ import annotations

from collections.abc import Collection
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
    MemoryExportEvidenceOutput,
    MemoryImportEvidenceInput,
)
from server.memory.app import evidence_transfer as transfer
from server.memory.app import labels
from server.memory.app.chunk_links import SOURCES_TABLE
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.evidence_import_world import ImportCH
from tests.unit.evidence_import_world import wired as wired  # the fixture

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SHADOW = "acme", "ns", "ns~derived"
VAULT = LabelSet(("vault#0",), (), "bot", "service_account")
TEXT = "the vault opens at the north door"
OTHER_TEXT = "the attic stays locked all winter"


async def _labelled(input: Any, chunks: Any, user: str | None) -> Any:
    return VAULT, user


async def _stored_set(*_a: Any, **_k: Any) -> None:
    return None


async def _imported(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[EvidenceChunk],
) -> KeptCH:
    """The rows a labelled import of `chunks`, each with no user, writes, in clickhouse-local
    beside u1's row of `vault_door` in the target."""
    writes, _ = wired
    monkeypatch.setattr(transfer, "_chunk_label", _labelled)
    monkeypatch.setattr(labels, "record_write", _stored_set)
    body = MemoryImportEvidenceInput(org=ORG, namespace=NS, agent="a", chunks=chunks)
    out = await transfer.handle_memory_import_evidence(body)
    assert out.chunks_written == len(chunks)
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
    assert [(r["namespace"], r["user_id"]) for r in found] == [(SHADOW, "-")] * len(chunks)
    return ch


@pytest.fixture
async def stored(
    tmp_path: Path, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> KeptCH:
    """A labelled import of one chunk with no user, linked to `vault_door`."""
    chunk = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    return await _imported(tmp_path, wired, monkeypatch, [chunk])


async def _export(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, high: Collection[str] = ()
) -> MemoryExportEvidenceOutput:
    """Session s1's chunks exported from `ch` to a reader of the shadow's label, with the
    keys of `high` held home."""

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == [NS]
        return LabelScope(targets=(NS,), shadows={SHADOW: (VAULT.label_set_id,)}, org=ORG)

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(high) & set(keys), set(keys))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(transfer, "get_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    return await transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org=ORG, namespace=NS, session_id="s1")
    )


async def test_a_labelled_chunk_is_exported_again_with_its_link_from_the_shadow(
    stored: KeptCH, every_row_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-export reads a chunk's links in the target alone: the labelled
    chunk, whose link is stored beside it in the shadow, would be served linked to no key,
    and its hold judged by its parent key alone."""
    page = await _export(stored, monkeypatch)
    assert [(c.content, c.memory_keys) for c in page.chunks] == [(TEXT, ["vault_door"])]


async def test_two_chunks_imported_at_one_position_are_each_named_with_their_own_links(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an imported chunk with no user is named with every link at its session
    and index: two chunks imported there would each be exported with the other's keys. A
    key linked at the position still holds both, since the link table keeps one row per
    position and key for chunks with no user."""
    chunks = [
        EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door", "shared"]),
        EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key", "shared"]),
    ]
    ch = await _imported(tmp_path, wired, monkeypatch, chunks)
    page = await _export(ch, monkeypatch)
    named = {c.content: set(c.memory_keys) for c in page.chunks}
    assert set(named) == {TEXT, OTHER_TEXT}
    assert named[TEXT] - {"shared"} == {"vault_door"}
    assert named[OTHER_TEXT] - {"shared"} == {"attic_key"}
    # `vault_door` is linked to the first chunk alone, and holds both.
    held = await _export(ch, monkeypatch, high={"vault_door"})
    assert (held.chunks, held.held_high) == ([], 2)


def _counts(ch: KeptCH) -> dict[str, str]:
    """What the census counts of a user in each chunk table."""
    (links,) = [s for s in census._CENSUS if s.table == "loom.memory_chunk_sources"]
    assert links.user_pred is not None
    return {"loom.memory_chunks": USER_CHUNKS, "loom.memory_chunk_sources": links.user_pred}


async def _left(ch: KeptCH, uid: str) -> dict[str, int]:
    return {
        table: int(
            (
                await ch.query_one(
                    f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}} AND {pred}",
                    {"org": ORG, "uid": uid},
                )
            )["n"]
        )
        for table, pred in _counts(ch).items()
    }


async def _copy(
    ch: KeptCH,
    writes: ImportCH,
    chunk: dict[str, Any] | None = None,
    link: dict[str, Any] | None = None,
    **both: Any,
) -> None:
    """The imported chunk and its link again, with `both` in each and `chunk` and `link`
    in their own row."""
    for table, over in (("loom.memory_chunks", chunk), (SOURCES_TABLE, link)):
        await ch.insert(table, [{**writes.inserts[table][0], **both, **(over or {})}])


async def test_a_user_erasure_deletes_the_shadow_chunk_of_a_key_the_target_holds(
    stored: KeptCH, wired: tuple[ImportCH, list[str]]
) -> None:
    """Fails when the chunk with no user, stored in the shadow, or its link there is
    matched under the shadow's name alone: u1's row of the key lies in the target, so an
    erasure of u1 would leave both and its census would not count them. A chunk with no
    user of another target, where u1 holds no row of the key, and u2's chunk of the key
    stay, and are never counted for u1."""
    await _copy(stored, wired[0], namespace="other~derived")
    await _copy(stored, wired[0], chunk={"user_id": "u2"}, import_user_id="u2")
    assert await _left(stored, "u1") == {"loom.memory_chunks": 1, "loom.memory_chunk_sources": 1}
    assert await _left(stored, "u2") == {"loom.memory_chunks": 1, "loom.memory_chunk_sources": 1}
    assert await memory_steps.delete_memory_chunks_by_user(ORG, "u1", ch=stored) == 1
    assert await steps_graph.delete_source_links_by_user(ORG, "u1", ch=stored) == 1
    assert await _left(stored, "u1") == {"loom.memory_chunks": 0, "loom.memory_chunk_sources": 0}
    for table in ("loom.memory_chunks", SOURCES_TABLE):
        rows = await stored.query_all(
            f"SELECT namespace, import_user_id FROM {table} FINAL"
            " WHERE tombstoned_at IS NULL ORDER BY namespace, import_user_id"
        )
        assert [(r["namespace"], r["import_user_id"]) for r in rows] == [
            (SHADOW, "u2"),
            ("other~derived", ""),
        ], table


async def test_a_user_erasure_deletes_the_target_chunk_of_a_key_the_shadow_holds(
    stored: KeptCH, wired: tuple[ImportCH, list[str]]
) -> None:
    """Fails when a chunk with no user, stored in the target, or its link there is matched
    under the target's name alone: u1's row of its key, which a label stored in the shadow,
    names the shadow, so an erasure of u1 would leave both and its census would not count
    them."""
    await stored.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, memory_key, version)"
        f" VALUES ('{ORG}', '{SHADOW}', 'a', 'u1', 'attic_key', 1)"
    )
    await _copy(
        stored,
        wired[0],
        chunk={"parent_memory_key": "attic_key", "label_set_id": 0},
        link={"memory_key": "attic_key"},
        namespace=NS,
        session_id="s2",
    )
    assert await _left(stored, "u1") == {"loom.memory_chunks": 2, "loom.memory_chunk_sources": 2}
    assert await memory_steps.delete_memory_chunks_by_user(ORG, "u1", ch=stored) == 2
    assert await steps_graph.delete_source_links_by_user(ORG, "u1", ch=stored) == 2
    assert await _left(stored, "u1") == {"loom.memory_chunks": 0, "loom.memory_chunk_sources": 0}
