"""An evidence export's chunk page as real SQL on clickhouse-local over the production
`loom.memory` and `loom.memory_chunks`: under `own`, of the label sets read on the caller's
own rows alone, the statement reads only the chunks cut from a live row the caller wrote in
one of those sets (`label_scope.OWN_ACTOR_KEYS`), so no chunk of another writer's row, of
a row that moved to another set or was deleted, or of no row is read to be left out; a
chunk of a set that carries no item follows the label condition. Under `none` it reads no
chunk of such a set. A row stored with '' for no user is the row of a chunk stored with
'-'."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_module
import server.memory.store as memory_repo
from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import chunk_links, evidence_transfer
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SHADOW = "team~derived"
ME, OTHER = "sa:x", "sa:w"
_AT = datetime(2026, 10, 1, 10)
# The scope the loader takes under `own`: the caller reads set 7 of the shadow, and set 9,
# whose items its per-item check admits and which holds a row it wrote, on its own rows
# alone.
SCOPE = LabelScope(
    targets=("team",),
    shadows={SHADOW: (7,)},
    own_only={SHADOW: frozenset({9})},
    own_actor=ME,
    org="acme",
)
# The scope the loader takes under `none`: set 9 is read on no row, and no writer is bound.
NONE_SCOPE = replace(SCOPE, own_only={}, own_actor="")


def _row(
    key: str,
    user: str,
    actor: str,
    label_set_id: int = 9,
    *,
    namespace: str = SHADOW,
    version: int = 1,
    gone: bool = False,
) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": "s1",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"{key} of {user or 'no user'}",
        "version": version,
        "created_at": _AT,
        "tombstoned_at": _AT if gone else None,
        "label_set_id": label_set_id,
        "actor": actor,
    }


_ROWS = [
    _row("mine", "u1", ME),
    _row("theirs", "u2", OTHER),
    # The caller's own row stored with '' for no user, whose chunk is stored with '-'.
    _row("unnamed", "", ME),
    # The caller's row moved from set 9 to set 7, and its row of set 9 deleted.
    _row("moved", "u1", ME),
    _row("moved", "u1", ME, 7, version=2),
    _row("gone", "u1", ME, gone=True),
    # Another writer's row of set 7, which carries no item, and a row of the namespace.
    _row("shared", "u2", OTHER, 7),
    _row("plain", "u1", OTHER, 0, namespace="team"),
]


def _chunk(
    parent: str, user: str, label_set_id: int = 9, namespace: str = SHADOW
) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": f"memory.set:{parent or 'orphan'}",
        "chunk_index": 0,
        "content_sha256": f"{parent or 'orphan'}".ljust(64, "0"),
        "content": f"a passage of {parent or 'no row'}",
        "embedding_model": "m",
        "embedding_dim": 2,
        "parent_memory_key": parent,
        "created_at": _AT,
        "tombstoned_at": None,
        "label_set_id": label_set_id,
    }


# Each live chunk left behind: those of the moved and the deleted rows, and one of set 9
# that names no row, kept live as a failed tombstone leaves them.
_CHUNKS = [
    _chunk("mine", "u1"),
    _chunk("theirs", "u2"),
    _chunk("unnamed", "-"),
    _chunk("moved", "u1"),
    _chunk("gone", "u1"),
    _chunk("", "u1"),
    _chunk("shared", "u2", 7),
    _chunk("plain", "u1", 0, "team"),
]


def _insert(table: str, rows: list[dict[str, Any]]) -> str:
    cols = ", ".join(rows[0])
    data = "\n".join(json.dumps(r, default=str) for r in rows)
    return f"INSERT INTO {table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"


class _Read(KeptCH):
    """A `KeptCH` that keeps the parent keys of the chunks each page statement read, and
    the positions each read of the chunks the caller admits at a page's positions bound and
    the hashes it found (`evidence_transfer._links_of`)."""

    chunks: list[list[str]]
    held: list[set[str]]
    positions: list[list[tuple[str, str, int]]]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        if "FROM loom.memory_chunks" in sql and "AS sha" in sql:
            self.held.append({str(r["sha"]) for r in rows})
            self.positions.append([tuple(p) for p in (params or {})["positions"]])
        elif "FROM loom.memory_chunks" in sql:
            self.chunks.append([str(r["parent_memory_key"]) for r in rows])
        return rows


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("own-chunks")
    KeptCH(path, ddl("memory"), ddl_less_vector_codec("memory_chunks"))
    run(
        ["USE loom", _insert("loom.memory", _ROWS), _insert("loom.memory_chunks", _CHUNKS)],
        "SELECT 1",
        path=path,
    )
    return path


@pytest.fixture
def local(stored: Path, monkeypatch: pytest.MonkeyPatch, no_blacklisted_values: None) -> _Read:
    """The export's statements on the stored rows, under `SCOPE`, or `NONE_SCOPE` under
    `none`, with no chunk linked to a key and no key marked."""
    ch = _Read(stored)
    ch.tables |= {"loom.memory", "loom.memory_chunks"}
    ch.chunks, ch.held, ch.positions = [], [], []

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == ["team"]
        return NONE_SCOPE if label_scope.request_mode() is Rows.NONE else SCOPE

    async def no_links(_ch: Any, **_k: Any) -> dict[tuple[str, int], list[str]]:
        return {}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(), set(keys))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(evidence_transfer, "get_client", lambda: ch)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", no_links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    return ch


@pytest.mark.parametrize(
    ("rows", "served"),
    [(Rows.OWN, ["mine", "plain", "shared", "unnamed"]), (Rows.NONE, ["plain", "shared"])],
    ids=["own", "none"],
)
async def test_a_chunk_page_reads_only_the_chunks_of_the_rows_it_serves(
    local: _Read, rows: Rows, served: list[str]
) -> None:
    """Fails when the statement reads a chunk of a set that carries items that is not cut
    from a live row the caller wrote in a set read on the caller's own rows, which the page
    would read only to leave out, or serves one; or when it leaves out the caller's own
    chunk of the set."""
    with per_item_scope.bound(PerItemScope(Items.NONE, rows, own_actor=ME, counts=True)):
        page = await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org="acme", namespace="team", kind="chunks", limit=20)
        )
    assert sorted(c.parent_memory_key for c in page.chunks) == served
    assert [sorted(read) for read in local.chunks] == [served]
    # The hold reads the chunks at the page's positions alone, under the page's condition:
    # none the page would not read.
    bound = [sorted((session, index) for _, session, index in at) for at in local.positions]
    assert bound == [sorted((c.session_id, c.chunk_index) for c in page.chunks)]
    assert all(held <= {c.content_sha256 for c in page.chunks} for held in local.held)
