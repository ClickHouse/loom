"""A labelled memory.import_evidence as real SQL on clickhouse-local: the chunk a label
stores in the derived shadow, with its link to a memory key beside it there, is exported
again with that link. Of chunks imported at one session and index, each is named and held
by the links of every chunk there the caller admits, in the target or the shadow: a key
two copies share stays on both, a chunk the caller does not admit takes no key off one it
admits and adds none, and in the target a link that names no chunk, as an older build wrote
it, still names the chunk there. An audit row of a chunk released on request names a key
that held it only when the caller reads its row. A user erasure of a key's
writer deletes a chunk stored with no user, and its link, when the writer's row of the key
lies under the same target, in the target or the shadow, as the erasure census counts them;
the chunks of another target and of another user stay. A capture's chunk a label stores in
the shadow with no user is the same row, and follows the same predicates."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from collections.abc import Collection
from datetime import datetime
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
# A removal the reader of `_export` does not hold: a chunk under it stays in the target.
GATE = "gate#0:everyone"
GATED = LabelSet((), (GATE,), "bot", "agent", declaration="implicit")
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


@pytest.fixture
async def stored_in_target(
    tmp_path: Path, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> KeptCH:
    """An unlabelled import of one chunk with no user, linked to `vault_door`."""
    chunk = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    return await _imported(tmp_path, wired, monkeypatch, (UNLABELLED, [chunk]))


async def _export(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    high: Collection[str] = (),
    include_high: bool = False,
    vault: bool = True,
    **page: Any,
) -> MemoryExportEvidenceOutput:
    """Session s1's chunks exported from `ch` to a reader of the target, and with `vault`
    of `VAULT` in the shadow, who does not hold `GATE`, with the keys of `high` held home,
    a page of `page` (`limit`, `cursor`)."""
    shadows = {SHADOW: (VAULT.label_set_id,)} if vault else {}

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == [NS]
        return LabelScope(targets=(NS,), unheld={NS: (GATE,)}, shadows=shadows, org=ORG)

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        return memory_repo.EvidenceMarks(set(high) & set(keys), set(keys))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(transfer, "get_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    return await transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(
            org=ORG, namespace=NS, session_id="s1", include_high=include_high, **page
        )
    )


async def test_a_labelled_chunk_is_exported_again_with_its_link_from_the_shadow(
    stored: KeptCH, every_row_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-export reads a chunk's links in the target alone: the labelled
    chunk, whose link is stored beside it in the shadow, would be served linked to no key,
    and its hold judged by its parent key alone."""
    page = await _export(stored, monkeypatch)
    assert [(c.content, c.memory_keys) for c in page.chunks] == [(TEXT, ["vault_door"])]


async def test_a_page_that_ends_on_one_of_two_copies_of_a_chunk_leaves_the_other_to_the_next(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same text imported with no label and under `VAULT`: two live chunks of one
    session, index, importer and hash, one in the target and one in its shadow. A page of
    one ends on the first, and the page its cursor asks for serves the second. Fails when
    the cursor names the four alone: the next page reads past both."""
    target = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    apart = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["attic_key"])
    ch = await _imported(tmp_path, wired, monkeypatch, (UNLABELLED, [target]), (VAULT, [apart]))
    first = await _export(ch, monkeypatch, limit=1)
    assert first.has_more and first.next_cursor
    second = await _export(ch, monkeypatch, limit=1, cursor=first.next_cursor)
    served = [(c.content, c.memory_keys) for c in [*first.chunks, *second.chunks]]
    assert served == [(TEXT, ["vault_door"]), (TEXT, ["attic_key"])]
    assert (second.has_more, second.next_cursor) == (False, "")
    # The cursor tells the two apart without naming the shadow.
    assert SHADOW not in base64.urlsafe_b64decode(first.next_cursor + "==").decode()


async def test_a_page_that_ends_on_the_shadow_copy_names_it_by_its_flag_alone(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both copies of a chunk, then a chunk at the next index, which sorts after the shadow
    copy: a page of one that serves the shadow copy has more, and its cursor names that
    copy by the 0/1 flag of the chunk address, never by the shadow's name. Fails when the
    cursor carries the namespace a chunk is stored in, which a reader of the target alone
    could decode."""
    target = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    apart = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["attic_key"])
    after = EvidenceChunk(
        session_id="s1", chunk_index=1, content=OTHER_TEXT, memory_keys=["ledger"]
    )
    calls = ((UNLABELLED, [target, after]), (VAULT, [apart]))
    ch = await _imported(tmp_path, wired, monkeypatch, *calls)
    first = await _export(ch, monkeypatch, limit=1)
    second = await _export(ch, monkeypatch, limit=1, cursor=first.next_cursor)
    assert [(c.content, c.memory_keys) for c in second.chunks] == [(TEXT, ["attic_key"])]
    assert second.has_more
    decoded = base64.urlsafe_b64decode(second.next_cursor + "==").decode()
    sha = hashlib.sha256(TEXT.encode()).hexdigest()
    assert json.loads(decoded) == ["s1", 0, "", sha, 1]
    assert SHADOW not in decoded
    third = await _export(ch, monkeypatch, limit=1, cursor=second.next_cursor)
    assert [(c.content, third.has_more, third.next_cursor) for c in third.chunks] == [
        (OTHER_TEXT, False, "")
    ]


@pytest.mark.parametrize("shadow_copy", [True, False], ids=["both_copies", "target_alone"])
async def test_a_reader_who_does_not_admit_the_shadow_copy_pages_as_if_it_were_not_there(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    shadow_copy: bool,
) -> None:
    """A page of one for a reader who does not admit `VAULT`, over the target copy with and
    without a copy under `VAULT` in the shadow: the same answer, the target copy with no
    more and no cursor. Fails when the hidden copy turns `has_more` on or leaves a cursor,
    which would tell the reader a chunk it may not read sorts after the one it got."""
    target = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door"])
    apart = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["attic_key"])
    calls = [(UNLABELLED, [target]), *([(VAULT, [apart])] if shadow_copy else [])]
    ch = await _imported(tmp_path, wired, monkeypatch, *calls)
    page = await _export(ch, monkeypatch, vault=False, limit=1)
    answer = ([(c.content, c.memory_keys) for c in page.chunks], page.has_more, page.next_cursor)
    assert answer == ([(TEXT, ["vault_door"])], False, "")
    assert page.held_high == 0


@pytest.mark.parametrize("label", [UNLABELLED, VAULT], ids=["target", "shadow"])
async def test_an_edited_reimport_names_and_holds_both_copies_by_the_keys_of_each(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    label: LabelSet,
) -> None:
    """An import, then an edited one at the same session and index sharing the key
    `shared`: both copies stay live, and the caller admits both. Fails when a copy loses a
    key the other links, `shared` above all, which the link table would keep once at the
    position, with the newer copy's hash, were each link not to name its chunk. `vault_door`,
    linked to the older copy alone, holds both."""
    first = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door", "shared"])
    edited = EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key", "shared"])
    ch = await _imported(tmp_path, wired, monkeypatch, (label, [first]), (label, [edited]))
    page = await _export(ch, monkeypatch)
    every = {"vault_door", "attic_key", "shared"}
    assert {c.content: set(c.memory_keys) for c in page.chunks} == {TEXT: every, OTHER_TEXT: every}
    held = await _export(ch, monkeypatch, high={"vault_door"})
    assert (held.chunks, held.held_high) == ([], 2)


@pytest.mark.parametrize(
    ("mine", "theirs"), [(VAULT, ATTIC), (UNLABELLED, GATED)], ids=["shadow", "target"]
)
async def test_a_chunk_the_caller_does_not_admit_takes_no_key_off_one_it_admits(
    tmp_path: Path,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    mine: LabelSet,
    theirs: LabelSet,
) -> None:
    """My chunk, then another at its session and index that the caller does not admit: one
    under a label set it does not read, in the shadow, or one carrying a removal it does
    not hold, in the target. Both link `shared`. Fails when `shared`, linked last by the
    other chunk, leaves mine: mine would be exported without its key held home, and
    `held_high` would tell whether a chunk the caller cannot read shares the key. Fails too
    when mine is named with `attic_key`, the other chunk's own key."""
    own = EvidenceChunk(session_id="s1", content=TEXT, memory_keys=["vault_door", "shared"])
    other = EvidenceChunk(session_id="s1", content=OTHER_TEXT, memory_keys=["attic_key", "shared"])
    ch = await _imported(tmp_path, wired, monkeypatch, (mine, [own]), (theirs, [other]))
    page = await _export(ch, monkeypatch, high={"attic_key"})
    assert [(c.content, set(c.memory_keys)) for c in page.chunks] == [
        (TEXT, {"vault_door", "shared"})
    ]
    assert page.held_high == 0
    held = await _export(ch, monkeypatch, high={"shared"})
    assert (held.chunks, held.held_high) == ([], 1)


async def test_a_link_that_names_no_chunk_names_the_target_chunk_at_its_position(
    stored_in_target: KeptCH,
    wired: tuple[ImportCH, list[str]],
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link an older build wrote names no chunk (no `evidence_id`) and carries the hash of
    its last writer, here a chunk no longer stored. Fails when the chunk in the target at
    its position is no longer named with it, and held by it."""
    await _copy(
        stored_in_target,
        wired[0],
        link={"memory_key": "ledger", "evidence_id": None, "content_sha256": "f" * 64},
    )
    page = await _export(stored_in_target, monkeypatch)
    assert [set(c.memory_keys) for c in page.chunks] == [{"vault_door", "ledger"}]
    held = await _export(stored_in_target, monkeypatch, high={"ledger"})
    assert (held.chunks, held.held_high) == ([], 1)


@pytest.mark.parametrize(
    ("namespace", "label_set_id"), [(NS, 0), (SHADOW, VAULT.label_set_id)], ids=["target", "shadow"]
)
async def test_two_captures_chunks_at_one_position_are_each_named_and_held_by_both(
    tmp_path: Path,
    every_row_read: None,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    label_set_id: int,
) -> None:
    """Two capture requests of session s1 each cut a chunk 0, of their own text, linked to
    a key through a turn of their own, which the caller admits alike. Fails when either
    chunk is exported without the other's key, or held back by its own key alone: a
    request numbers its chunks from 0, so a chunk with no user was named and held by every
    capture link at its session and index, and is by those of every chunk there the caller
    admits."""
    ch = KeptCH(tmp_path, ddl_less_vector_codec("memory_chunks"), ddl("memory_chunk_sources"))
    at = {"org": ORG, "namespace": namespace, "agent": "a", "session_id": "s1", "chunk_index": 0}
    stamp = {"created_at": datetime(2026, 1, 1, 9, 0, 0)}
    for text, key in ((TEXT, "vault_door"), (OTHER_TEXT, "attic_key")):
        sha = hashlib.sha256(text.encode()).hexdigest()
        chunk = {"user_id": "-", "content": text, "content_sha256": sha, "parent_memory_key": key}
        capture = {"source_url": "memory.set_from_messages:s1", "source_class": "extracted"}
        vector = {"embedding": [0.5, 0.5], "embedding_dim": 2, "label_set_id": label_set_id}
        await ch.insert("loom.memory_chunks", [{**at, **chunk, **capture, **vector, **stamp}])
        turn = {"memory_key": key, "evidence_id": str(uuid.uuid4())}
        await ch.insert(SOURCES_TABLE, [{**at, "content_sha256": sha, **turn, **stamp}])
    page = await _export(ch, monkeypatch)
    both = {"vault_door", "attic_key"}
    assert {c.content: set(c.memory_keys) for c in page.chunks} == {TEXT: both, OTHER_TEXT: both}
    for key in both:
        held = await _export(ch, monkeypatch, high={key})
        assert (held.chunks, held.held_high) == ([], 2), key


@pytest.mark.parametrize(
    ("readable", "audited"),
    [
        (
            True,
            [["attic_key", "attic_key", "vault_door"], ["vault_door", "attic_key", "vault_door"]],
        ),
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
    names it while the caller reads none (`hidden_keys`). Each row names the chunk's parent
    key, then the keys it is exported with."""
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
