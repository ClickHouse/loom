"""memory.copy_to and memory.cross_promote store the copy with its search document, embedded
in the call as memory.set embeds a write, so a search finds the copy as soon as the call
answers, with no embedding worker running.

Every search leg but loom_search's profile leg reads `loom.memory_embeddings` rows with
`embedding_dim > 0` (`search_sql._build_where`): a copy left with the embedding worker's
dim-0 stub is found by no search, even for its exact text, until the worker fills it.

These tests fail when a copy is written without its search document, when the document's
identity, version, hash or texts are not the copy's and the embedder's, when its dates,
concepts and age are not the copy row's, when a 'high', episodic or profile copy is given
one, when loom_search's profile leg does not return a profile copy, when a copy is written
although its embedding failed, when a copy whose publication is pending under the Postgres
authority answers as written, when a copy on ClickHouse does not fold its document into the
BM25 statistics as a late write, when a source that carries a label or a removal is copied
into another namespace, when a copy leaves its destination unable to be snapshotted or
exported, and when a copy into the source's own namespace drops a removal from its row or its
search document."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, pg_lease
from server.core.errors import LabelledCopyRefusedError
from server.core.hashing import sha256_value_json
from server.embedding import get_embedder
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
from server.memory.app import copy_ops
from server.memory.app.loom_search.fanout import profile_hit_matches
from server.memory.app.profile_search import search_profile
from server.memory.domain.embed_text import embedding_texts
from server.memory.store import MemoryRow, reads
from server.memory.store import rows as memory_rows
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_MID = "11111111-1111-1111-1111-111111111111"
_VALUE = "Deploys freeze on Fridays after 3pm."


def _row(namespace: str, **over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": _MID,
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploy/freeze",
        "memory_type": "semantic",
        "value": _VALUE,
        "content_sha256": sha256_value_json(json.dumps(_VALUE)),
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**{**fields, **over})


@dataclass
class _Writes:
    """What the copy wrote: version rows alone, and version rows with their documents."""

    plain: list[dict[str, Any]] = field(default_factory=list)
    documented: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    queued: list[dict[str, Any]] = field(default_factory=list)
    audited: list[str] = field(default_factory=list)
    indexed: list[dict[str, Any]] = field(default_factory=list)
    source: MemoryRow = field(default_factory=lambda: _row("A"))
    # False while the publication is pending: `insert_documented_versions` answers it, and
    # `insert_memory_versions` raises PublicationPending, as commit_and_publish does.
    published: bool = True

    def rows(self) -> list[dict[str, Any]]:
        return self.plain + [row for row, _ in self.documented]


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Writes]:
    seen = _Writes()

    async def _plain(rows: list[dict[str, Any]], **_: Any) -> int:
        seen.plain.extend(rows)
        if not seen.published:
            raise pg_lease.PublicationPending()
        return len(rows)

    async def _documented(
        rows: list[dict[str, Any]], documents: list[dict[str, Any]], **_: Any
    ) -> bool:
        seen.documented.extend(zip(rows, documents, strict=True))
        return seen.published

    async def _queued(rows: list[dict[str, Any]], **_: Any) -> None:
        seen.queued.extend(rows)

    async def _by_key(identity: Any, key: str, **_: Any) -> MemoryRow:
        return seen.source

    async def _by_id(memory_id: str, **_: Any) -> MemoryRow:
        return seen.source

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _plain_ns(org: str, namespace: str) -> bool:
        return False

    async def _audit(*, event_type: str, **_: Any) -> None:
        seen.audited.append(event_type)

    def _late(rows: list[dict[str, Any]], **_: Any) -> None:
        seen.indexed.extend(rows)

    monkeypatch.setattr(memory_repo, "insert_memory_versions", _plain)
    monkeypatch.setattr(memory_repo, "insert_documented_versions", _documented)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", _queued)
    monkeypatch.setattr(memory_repo, "get_by_key", _by_key)
    monkeypatch.setattr(memory_repo, "get_by_id", _by_id)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", _none)
    monkeypatch.setattr("server.memory.app.copy_ops.hear_new_rows", _none)
    monkeypatch.setattr("server.observability.audit.emit", _audit)
    monkeypatch.setattr("server.memory.app.after_write.index_late_rows", _late)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr("server.auth.authz.may_be_restricted", _plain_ns)
    set_current_auth(
        AuthInfo(
            subject="alice",
            org="o",
            namespaces=("A", "b"),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    yield seen
    set_current_auth(None)


async def _copy_to() -> None:
    await copy_ops.handle_memory_copy_to(
        MemoryCopyToInput(
            from_org="o", from_namespace="A", memory_key="deploy/freeze", to_namespace="b"
        )
    )


async def _cross_promote() -> None:
    await copy_ops.handle_memory_cross_promote(
        MemoryCrossPromoteInput(
            from_org="o", from_namespace="A", from_memory_id=_MID, to_namespace="b"
        )
    )


COPIES = [_copy_to, _cross_promote]


@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_copy_is_written_with_its_search_document(writes: _Writes, copy: Any) -> None:
    writes.source = _row(
        "A",
        temporal_anchor=datetime(2026, 3, 1),
        temporal_confidence=0.8,
        concepts=["deploy"],
        mentioned_at=datetime(2026, 3, 2),
    )
    await copy()
    assert writes.plain == [] and writes.queued == []
    ((row, document),) = writes.documented
    embedder = get_embedder()
    excerpt, embed_text, key_text = embedding_texts(
        row["memory_type"], writes.source.value, row["value"], row["memory_key"]
    )
    identity = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    assert [document[c] for c in identity] == [row[c] for c in identity]
    assert document["namespace"] == "b"
    assert document["version"] == row["version"]
    assert document["content_sha256"] == row["content_sha256"] == writes.source.content_sha256
    assert document["memory_type"] == row["memory_type"]
    assert document["status"] == row["status"] == "active"
    assert document["source_class"] == row["source_class"]
    assert document["tombstoned_at"] is None
    # The copy's own dates and concepts: a copied extraction memory stays in the dated
    # query's anchor pool, and its document is as old as its row.
    carried = ("created_at", "temporal_anchor", "temporal_confidence", "concepts", "mentioned_at")
    assert [document[c] for c in carried] == [row[c] for c in carried]
    assert row["temporal_anchor"] is not None and row["concepts"] == ["deploy"]
    assert document["content_excerpt"] == excerpt
    assert (document["embedding_model"], document["embedding_dim"]) == (
        embedder.model_name,
        embedder.dim,
    )
    assert list(document["embedding"]) == (await embedder.embed_many([embed_text]))[0]
    assert key_text and document["memory_key_embedding_dim"] == embedder.dim
    assert list(document["memory_key_embedding"]) == (await embedder.embed_many([key_text]))[0]


LABELLED = {
    # Stored in A's derived shadow: its name alone is refused.
    "shadow_name": {"namespace": "A~derived"},
    # Written from a read of r1 and stored in A's derived shadow, as the source read
    # returns it to a reader of both.
    "shadow": {"namespace": "A~derived", "label_set_id": 7, "input_namespaces": ["r1#0"]},
    # Stored in A, carrying the removal of a namespace A's default label holds: b's summary
    # lists no such removal, and b's readers need not read finance.
    "removal": {"reach_removed": ["finance#0:default_label"]},
    # Carrying a removal of b itself: no reader of b needs it, and b's copy would carry it,
    # so b would refuse a snapshot and an export.
    "removal_of_b": {"reach_removed": ["b#2:everyone"]},
    # Stored in A with a label set, outside a shadow.
    "label_set": {"label_set_id": 7, "input_namespaces": ["r1#0"]},
}


@pytest.mark.parametrize("label", LABELLED.values(), ids=LABELLED.keys())
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_source_that_carries_a_label_is_refused_before_any_write(
    writes: _Writes, copy: Any, label: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy of a labelled source reaches the destination's blacklist or the
    embedder, or is written, queued, audited or indexed: the copy lands in the destination
    itself, whose reads check no label, and would be served to every reader there."""
    checked: list[dict[str, Any]] = []

    async def _blacklist(**named: Any) -> None:
        checked.append(named)

    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", _blacklist)
    # An embedding would fail the copy with the provider's error.
    monkeypatch.setattr("server.memory.app.copy_ops.get_embedder", lambda: _Down())
    writes.source = _row("A").model_copy(update=label)
    with pytest.raises(LabelledCopyRefusedError) as refused:
        await copy()
    assert (refused.value.status_code, refused.value.code) == (422, "LABELLED_COPY_REFUSED")
    assert "~derived" not in str(refused.value)
    assert checked == []
    assert writes.rows() == [] and writes.queued == []
    assert writes.audited == [] and writes.indexed == []


# Every label column a source may carry beside none: the labelled ones are refused, and
# the others are copied into a row the destination's snapshot and an instance export take.
UNLABELLED = {"plain": {}, "derived_from_run": {"derived_from_run": "run-1"}}
SOURCES = {
    **{k: (v, False) for k, v in UNLABELLED.items()},
    **{k: (v, True) for k, v in LABELLED.items()},
}


@pytest.mark.parametrize(("label", "refused"), SOURCES.values(), ids=SOURCES.keys())
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_copy_into_another_namespace_never_labels_the_destination(
    writes: _Writes, copy: Any, label: dict[str, Any], refused: bool
) -> None:
    """Fails when a labelled source is copied, when an unlabelled one is refused, or when
    a copy into another namespace is written with a label column, which would make the
    destination refuse `namespace.snapshot` (`labels_not_in_release`) and an instance
    export that selects it, for no reader's benefit."""
    from server.cli.instance_export import refuse_labelled
    from server.memory.app.snapshot_rows import snapshot_fields

    writes.source = _row("A").model_copy(update=label)
    if refused:
        with pytest.raises(LabelledCopyRefusedError):
            await copy()
        assert writes.rows() == []
        return
    await copy()
    ((row, document),) = writes.documented
    assert row["namespace"] == "b" and not label_scope.is_labelled(row)
    assert (row["derived_from_run"], row["label_set_id"], list(row["reach_removed"])) == ("", 0, [])
    assert (document["label_set_id"], list(document["reach_removed"])) == (0, [])
    snapshot_fields(row, keep=set())
    refuse_labelled(row, "o", "b", "memory")


@pytest.mark.asyncio
async def test_a_copy_into_its_own_namespace_keeps_a_removal(writes: _Writes) -> None:
    """Fails when a copy into the source's own namespace is refused for a removal, or
    drops it from its row or its search document: the copy is stored where the row is,
    whose summary tests the removal as it tests the row's, and a search leg tests it on
    the document."""
    writes.source = _row("b", reach_removed=["finance#0:default_label"])
    await copy_ops.handle_memory_copy_to(
        MemoryCopyToInput(
            from_org="o",
            from_namespace="b",
            memory_key="deploy/freeze",
            to_namespace="b",
            target_key="deploy/freeze-copy",
        )
    )
    ((row, document),) = writes.documented
    assert (row["namespace"], row["memory_key"]) == ("b", "deploy/freeze-copy")
    for column in ("label_set_id", "reach_removed"):
        assert document[column] == row[column] == getattr(writes.source, column), column
    assert row["reach_removed"] == ["finance#0:default_label"]


@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_source_that_cites_a_run_alone_is_copied_without_it(
    writes: _Writes, copy: Any
) -> None:
    """`derived_from_run` alone is no label, since no read checks it: the copy is written,
    citing no run, so the destination's snapshot carries it."""
    writes.source = _row("A", derived_from_run="run-1")
    await copy()
    ((row, _),) = writes.documented
    assert (row["namespace"], row["derived_from_run"]) == ("b", "")
    assert not label_scope.is_labelled(row)


@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_high_sensitivity_copy_has_no_search_document(writes: _Writes, copy: Any) -> None:
    """A 'high' row is kept out of every search leg by having no embedding row, as
    memory.set stores one."""
    writes.source = _row("A", sensitivity="high")
    await copy()
    assert writes.documented == [] and writes.queued == []
    (row,) = writes.plain
    assert (row["namespace"], row["sensitivity"]) == ("b", "high")


@pytest.mark.parametrize("memory_type", ["episodic", "profile"])
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_an_episodic_or_profile_copy_has_no_search_document(
    writes: _Writes, copy: Any, memory_type: str
) -> None:
    """An episodic or a profile row has no embedding row (`is_embedded`), as memory.set
    stores one, so the copy has none either: no search returns an episodic copy, and
    loom_search's profile leg reads a profile copy's row itself (the test below)."""
    writes.source = _row("A", memory_type=memory_type)
    await copy()
    assert writes.documented == [] and writes.queued == []
    (row,) = writes.plain
    assert (row["namespace"], row["memory_type"]) == ("b", memory_type)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_the_profile_leg_finds_a_profile_copy(
    writes: _Writes, copy: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row a profile copy stores is not one loom_search's profile leg
    returns in the target namespace: its statements run on the copy as stored."""
    writes.source = _row("A", memory_type="profile")
    await copy()
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.insert("loom.memory", writes.plain)
    # A floor of 0 turns scoring by meaning off: the word rule alone, with no embedder.
    monkeypatch.setattr(settings, "mcp_loom_search_profile_min_similarity", 0.0)
    hits = await search_profile(
        "o", ["b"], "freeze", top_k=5, lexical=profile_hit_matches, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [h["label"] for h in hits] == ["deploy/freeze"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("removed", [[], ["finance#0:default_label"]], ids=["plain", "removal"])
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_stored_source_is_judged_by_the_removals_its_read_returns(
    writes: _Writes, copy: Any, removed: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source is stored with its removals and read by the server's own statements:
    fails when the read does not carry `reach_removed` into the row the copy judges, so a
    removal is copied, or when the stored row without one is not copied."""
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.insert(
        "loom.memory", [memory_rows.build_memory_version_row(_row("A", reach_removed=removed))]
    )

    async def by_key(identity: Any, key: str, **named: Any) -> MemoryRow | None:
        return await reads.get_by_key(identity, key, ch=ch, **named)

    async def by_id(memory_id: str, **named: Any) -> MemoryRow | None:
        return await reads.get_by_id(memory_id, ch=ch, **named)

    monkeypatch.setattr(memory_repo, "get_by_key", by_key)
    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    if removed:
        with pytest.raises(LabelledCopyRefusedError):
            await copy()
        assert writes.rows() == [] and writes.audited == []
        return
    await copy()
    ((row, _),) = writes.documented
    assert (row["namespace"], row["value"], row["reach_removed"]) == ("b", json.dumps(_VALUE), [])


class _Down:
    model_name = "down"
    dim = 8

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("the embedding provider is down")


@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_copy_whose_embedding_fails_writes_nothing(
    writes: _Writes, copy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The embedder is called before anything is written, as memory.set calls it: its
    failure refuses the copy whole."""
    monkeypatch.setattr("server.memory.app.copy_ops.get_embedder", lambda: _Down())
    with pytest.raises(RuntimeError, match="provider is down"):
        await copy()
    assert writes.rows() == [] and writes.queued == []


@pytest.mark.parametrize("high", [False, True], ids=["documented", "high"])
@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_copy_whose_publication_is_pending_answers_503_after_its_audit(
    writes: _Writes, copy: Any, high: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a committed copy whose ClickHouse rows the lanes still
    owe answers PUBLICATION_PENDING, as memory.set does, once its audit row is filed, with
    or without a search document; the lane that publishes it folds it into the BM25
    statistics."""
    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    writes.published = False
    if high:
        writes.source = _row("A", sensitivity="high")
    with pytest.raises(pg_lease.PublicationPending):
        await copy()
    assert (len(writes.plain), len(writes.documented)) == ((1, 0) if high else (0, 1))
    assert len(writes.audited) == 1 and writes.indexed == []


@pytest.mark.parametrize("copy", COPIES, ids=["copy_to", "cross_promote"])
@pytest.mark.asyncio
async def test_a_copy_on_clickhouse_folds_its_document_into_the_bm25_statistics(
    writes: _Writes, copy: Any
) -> None:
    """Its version is drawn before the embedding call, so a slow embed makes it a late row
    the statistics' own pass misses, as memory.set's (`after_write.index_late_rows`)."""
    await copy()
    ((_, document),) = writes.documented
    assert writes.indexed == [document]
