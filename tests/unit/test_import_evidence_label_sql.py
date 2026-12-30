"""A labelled memory.import_evidence as real SQL on clickhouse-local: the chunk a label
stores in the derived shadow, with its link to a memory key beside it there, is exported
again with that link. Of two chunks imported at one session and index, those in the target
are each named with every link there and those in the shadow with their own, a key a newer
copy shares landing on it alone; a link of a chunk the caller admits there holds both, one
of a chunk it does not admit holds nothing, and an audit row of a chunk released on request
names a key that held it only when the caller reads its row. A user erasure of a key's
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
from server.observability import audit
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.evidence_import_world import ImportCH
from tests.unit.evidence_import_world import wired as wired  # the fixture

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SHADOW = "acme", "ns", "ns~derived"
VAULT = LabelSet(("vault#0",), (), "bot", "service_account")
ATTIC = LabelSet(("attic#0",), (), "bot", "service_account")
UNLABELLED = LabelSet((), (), "bot", "agent", declaration="implicit")
TEXT = "the vault opens at the north door"
OTHER_TEXT = "the attic stays locked all winter"


async def _stored_set(*_a: Any, **_k: Any) -> None:
    return None


async def _imported(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    *calls: tuple[LabelSet, list[EvidenceChunk]],
) -> KeptCH:
    """The rows the imports of `calls`, each of chunks with no user under its label, write
    in turn, in clickhouse-local beside u1's row of `vault_door` in the target."""
    writes, _ = wired
    monkeypatch.setattr(labels, "record_write", _stored_set)
    for label, chunks in calls:

        async def labelled(input: Any, sent: Any, user: str | None, label: LabelSet = label) -> Any:
            return label, user

        monkeypatch.setattr(transfer, "_chunk_label", labelled)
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
    stored = sorted((SHADOW if label.stored_apart else NS, "-") for label, c in calls for _ in c)
    assert sorted((r["namespace"], r["user_id"]) for r in found) == stored
    return ch


@pytest.fixture
async def stored(
    tmp_path: Path, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> KeptCH:
    """A labelled import of one chunk with no user, linked to `vault_door`."""
    chunk = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    return await _imported(tmp_path, wired, monkeypatch, (VAULT, [chunk]))


async def _export(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    high: Collection[str] = (),
    include_high: bool = False,
) -> MemoryExportEvidenceOutput:
    """Session s1's chunks exported from `ch` to a reader of the target and of `VAULT` in
    the shadow, with the keys of `high` held home."""

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == [NS]
        return LabelScope(targets=(NS,), shadows={SHADOW: (VAULT.label_set_id,)}, org=ORG)

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(high) & set(keys), set(keys))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(transfer, "get_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    return await transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org=ORG, namespace=NS, session_id="s1", include_high=include_high)
    )


async def test_a_labelled_chunk_is_exported_again_with_its_link_from_the_shadow(
    stored: KeptCH, every_row_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-export reads a chunk's links in the target alone: the labelled
    chunk, whose link is stored beside it in the shadow, would be served linked to no key,
    and its hold judged by its parent key alone."""
    page = await _export(stored, monkeypatch)
    assert [(c.content, c.memory_keys) for c in page.chunks] == [(TEXT, ["vault_door"])]


@pytest.mark.parametrize(
    ("label", "older", "newer"),
    [
        (UNLABELLED, {"vault_door", "attic_key", "shared"}, {"vault_door", "attic_key", "shared"}),
        (VAULT, {"vault_door"}, {"attic_key", "shared"}),
    ],
    ids=["target", "shadow"],
)
async def test_an_edited_reimport_names_each_copy_by_the_name_it_is_stored_in(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    label: LabelSet,
    older: set[str],
    newer: set[str],
) -> None:
    """An import, then an edited one at the same session and index sharing the key
    `shared`: both copies stay live. Fails when a copy in the target is named with less
    than every link at its position, as before labels, or a copy in the shadow with links
    of another chunk there, which can be under a label set the caller does not admit. The
    link table keeps one row per position and key, with the newer copy's hash, so in the
    shadow `shared` names the newer copy alone. `vault_door`, linked to the older copy
    alone, holds both either way."""
    first = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door", "shared"])
    edited = EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key", "shared"])
    ch = await _imported(tmp_path, wired, monkeypatch, (label, [first]), (label, [edited]))
    page = await _export(ch, monkeypatch)
    named = {c.content: set(c.memory_keys) for c in page.chunks}
    assert named == {TEXT: older, OTHER_TEXT: newer}
    held = await _export(ch, monkeypatch, high={"vault_door"})
    assert (held.chunks, held.held_high) == ([], 2)


async def test_a_link_of_a_chunk_the_caller_does_not_admit_holds_nothing(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a chunk in the shadow is held back by a link of another chunk at its
    position whose label the caller's read does not admit: `held_high` would tell the
    caller that such a chunk is linked to a key held home."""
    mine = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    theirs = EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key"])
    ch = await _imported(tmp_path, wired, monkeypatch, (VAULT, [mine]), (ATTIC, [theirs]))
    page = await _export(ch, monkeypatch, high={"attic_key"})
    assert ([c.content for c in page.chunks], page.held_high) == ([TEXT], 0)


@pytest.mark.parametrize(
    ("readable", "audited"),
    [
        (True, [["attic_key", "attic_key"], ["vault_door", "vault_door", "attic_key"]]),
        # The sibling's own parent key is hidden too: it is left out, and audited with nothing.
        (False, [["vault_door", "vault_door"]]),
    ],
    ids=["readable", "hidden"],
)
async def test_an_audit_row_names_a_key_that_held_its_chunk_only_when_the_caller_reads_it(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    readable: bool,
    audited: list[list[str]],
) -> None:
    """A chunk in the shadow held back by `attic_key`, the link of another chunk the caller
    admits at its position, and released on request (`include_high`). Fails when its
    `memory.sensitive_read` row leaves out that key while the caller reads a row of it, or
    names it while the caller reads none (`hidden_keys`)."""
    mine = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    sibling = EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key"])
    ch = await _imported(tmp_path, wired, monkeypatch, (VAULT, [mine]), (VAULT, [sibling]))
    subjects: list[dict[str, Any]] = []

    async def emit_many(_event: str, **kw: Any) -> None:
        subjects.extend(kw["subjects"])

    async def hidden_keys(*_a: Any, **_k: Any) -> memory_repo.HiddenKeys:
        return memory_repo.HiddenKeys(set() if readable else {"attic_key"}, set())

    monkeypatch.setattr(audit, "emit_many", emit_many)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    page = await _export(ch, monkeypatch, high={"attic_key"}, include_high=True)
    assert TEXT in {c.content for c in page.chunks}
    assert sorted(s["memory_keys"] for s in subjects) == audited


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
