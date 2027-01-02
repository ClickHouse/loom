"""Every rewrite carries the label columns from the row it replaces, and a new key takes the
defaults (docs/architecture/labels.md, "Every rewrite carries them"). No build writes a
label yet; these rows stand for one a later build wrote."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import label_scope
from server.knowledge.app import reports as reports_app
from server.knowledge.domain import reports as report_rules
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory import store as mr
from server.memory.app import pg_delivery, snapshot_rows
from server.memory.store import pg_memory, record_rewrites, records, session_briefs
from server.memory.store.rows import memory_head_state
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl, run
from tests.unit.memory_rows import memory_head

LABEL = {
    "input_namespaces": ["finance#7", "user:alice"],
    "label_set_id": 2**63 + 5,
    "reach_removed": ["hr#3:declassified"],
    "derived_from_run": "run-1",
}
DEPENDENT = {"label_set_id": LABEL["label_set_id"], "reach_removed": LABEL["reach_removed"]}
UNLABELLED = {"label_set_id": 0, "reach_removed": []}
NOW = datetime(2031, 5, 7, 12, 0, 0)


def _labels(row: Any, columns: Any = label_scope.HEAD_COLUMNS) -> dict[str, Any]:
    return label_scope.carried(row, columns)


_LOCAL = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
_KEY = ("o", "n", "a", "-", "-", "k")


class _Embedder:
    model_name, dim = "m", 2


async def _stored(tmp_path: Path, **over: Any) -> KeptCH:
    """clickhouse-local on the production tables, holding one labelled head of `_KEY` in
    loom.memory and its history: a case reads it back through its own path's statement,
    so a read that leaves the label columns out fails it."""
    org, namespace, agent, user_id, session_id, memory_key = _KEY
    kept = KeptCH(tmp_path, *EMBEDDINGS, ddl("memory"), ddl("memory_versions"))
    row = {
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": memory_key,
        "memory_type": "semantic",
        "value": '"Alice lives in Paris"',
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "content_sha256": "c" * 64,
        "version": 5,
        "created_at": NOW,
        **LABEL,
        **over,
    }
    for table in ("loom.memory", "loom.memory_versions"):
        await kept.insert(table, [row])
    return kept


def _embedding_inserts(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[dict[str, Any]]:
    """The rows each `insert_embedding_rows` of `module` writes, all admitted."""
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], **_k: Any) -> list[dict[str, Any]]:
        written.extend(rows)
        return rows

    monkeypatch.setattr(module, "insert_embedding_rows", insert)
    return written


async def _head(kept: KeptCH) -> Any:
    """`_KEY`'s head as a write path reads the row it replaces (`get_by_key`)."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    org, namespace, agent, user_id, session_id, memory_key = _KEY
    identity = mr.Identity(
        org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id
    )
    head = await mr.get_by_key(
        identity, memory_key, scope=WHOLE_NAMESPACE, ch=kept, include_tombstoned=True
    )
    assert head is not None
    return head


# --- memory --------------------------------------------------------------------------


def test_a_memory_version_carries_the_label_of_the_row_it_replaces() -> None:
    head = memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    assert _labels(head) == LABEL
    assert _labels(mr.build_memory_version_row(head, tombstoned_at=NOW)) == LABEL
    revised = mr.build_revision_row(head, {"value": "w", "memory_type": "fact"})
    assert _labels(revised) == LABEL


def test_a_first_version_takes_the_defaults() -> None:
    row = mr.build_first_version_row({"memory_key": "k", "value": "v"}, now=NOW)
    assert _labels(row) == label_scope.head_defaults()


def _dependent(row: Any) -> dict[str, Any]:
    return {c: row[c] for c in DEPENDENT}


def _version_row(**over: Any) -> dict[str, Any]:
    head = memory_head(
        org="o", namespace="n", memory_key="k", value="v", memory_type="semantic", **LABEL
    )
    return mr.build_memory_version_row(head, **over)


@pytest.mark.parametrize("labelled", [True, False])
def test_a_search_document_takes_its_memory_rows_dependent_columns(labelled: bool) -> None:
    # memory.set's, a copy's and every revision a Postgres lane publishes.
    row = _version_row(**({} if labelled else label_scope.head_defaults()))
    want = DEPENDENT if labelled else UNLABELLED
    document = mr.search_document_row(
        row,
        embedding_model="m",
        embedding=[0.0, 1.0],
        key_embedding=[0.0, 0.0],
        key_text="",
        excerpt="v",
    )
    assert _dependent(document) == want
    assert _dependent(pg_delivery.search_document(row, None, "m")) == want


async def test_a_bulk_entry_over_a_labelled_key_keeps_the_label_on_its_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_bulk_rows_carry_labels import _build, _stored

    state = await _build(
        monkeypatch, _stored(**LABEL), {"memory_key": "k", "value": "Alice lives in Paris"}
    )
    (row,), (document,) = state.memory_rows, state.embedding_rows
    assert _labels(row) == LABEL
    assert _dependent(document) == DEPENDENT


async def test_memory_set_over_a_labelled_key_keeps_the_label_on_its_dependents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import set_chunks
    from server.memory.app import write as write_app
    from server.settings import settings
    from tests.unit import test_memory_set_chunks as harness

    head = memory_head(
        org="test",
        namespace="ops-alerts",
        agent="sre",
        memory_key=harness._KEY,
        value="Paragraph 0: the replica kept up.",
        memory_type="semantic",
        **LABEL,
    )

    async def served(*_a: Any, **_k: Any) -> bool:
        return True

    async def stored_heads(*_a: Any, **_k: Any) -> list[Any]:
        return [head]

    # The namespaces LABEL names are in the incarnations its entries name.
    async def facts(_org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        now = {"finance": 7, "hr": 3}
        return {n: NamespaceLabelFacts(incarnation=now.get(n, 0)) for n in names}

    ch = harness._CH()
    harness._wire_set(monkeypatch, ch, harness._BatchEmbedder())
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48, raising=False)
    monkeypatch.setattr(set_chunks, "_head_still_embedded", served)
    monkeypatch.setattr("server.memory.store.live_heads_of_key", stored_heads)
    await write_app.handle_memory_set(harness._input(harness._NOTE_5KB))
    # The row stores the served version's label (`labels.stored_label`), under the id of
    # the label set it makes, and its dependents carry that label.
    (row,) = ch.rows_for("loom.memory")
    kept = {k: LABEL[k] for k in ("input_namespaces", "reach_removed")}
    assert {k: row[k] for k in kept} == kept and row["label_set_id"]
    dependent = {"label_set_id": row["label_set_id"], "reach_removed": LABEL["reach_removed"]}
    (document,) = ch.rows_for("loom.memory_embeddings")
    assert _dependent(document) == dependent
    chunks = ch.rows_for("loom.memory_chunks")
    assert chunks and all(_dependent(c) == dependent for c in chunks)


async def test_set_chunks_of_a_new_key_take_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import set_chunks
    from server.settings import settings
    from tests.unit import test_memory_set_chunks as harness

    async def served(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48, raising=False)
    monkeypatch.setattr(set_chunks, "_head_still_embedded", served)
    ch = harness._CH()
    await set_chunks.write_set_chunks(
        harness._input(harness._NOTE_5KB), head={}, ch=ch, embedder=harness._BatchEmbedder()
    )
    chunks = ch.rows_for("loom.memory_chunks")
    assert chunks and all(_dependent(c) == UNLABELLED for c in chunks)


def test_a_postgres_head_keeps_the_label_and_a_row_without_one_reads_the_defaults() -> None:
    row = mr.build_memory_version_row(
        memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    )
    assert _labels(pg_memory.decode_row(pg_memory.encode_row(row))) == LABEL
    plain = mr.build_first_version_row({"memory_key": "k", "value": "v"}, now=NOW)
    encoded = pg_memory.sparse_row(pg_memory.encode_row(plain))
    assert not set(label_scope.HEAD_COLUMNS) & set(encoded)  # a default is not stored
    assert _labels(pg_memory.decode_row(encoded)) == label_scope.head_defaults()


def test_the_label_is_outside_the_head_state_and_travels_in_a_snapshot_as_its_entries() -> None:
    labelled = memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    plain = labelled.model_copy(update=label_scope.head_defaults())
    assert memory_head_state(labelled) == memory_head_state(plain)
    carried = set(label_scope.HEAD_COLUMNS) & set(snapshot_rows.SNAPSHOT_COLUMNS)
    assert carried == {"input_namespaces", "reach_removed"}


def test_a_snapshot_carries_a_rows_entries_and_removals_alone() -> None:
    # The set id is computed again on restore, and the cited run is left out. The statement
    # selects every label column, which the snapshot reads to refuse a labelled row until
    # every build restores labels (`read_namespace`).
    for c in label_scope.HEAD_COLUMNS:
        assert c in snapshot_rows.SNAPSHOT_SELECT
    row = {**_version_row(**LABEL), "memory_id": "m"}
    fields = snapshot_rows.snapshot_fields(row, set(snapshot_rows.SNAPSHOT_COLUMNS))
    assert {c: fields.get(c) for c in label_scope.HEAD_COLUMNS} == {
        "input_namespaces": LABEL["input_namespaces"],
        "label_set_id": None,
        "reach_removed": LABEL["reach_removed"],
        "derived_from_run": None,
    }


class _Written(Exception):
    """The export got past every check to its first section."""


def _label_settings_export(monkeypatch: pytest.MonkeyPatch, rows: list[str]) -> Any:
    """A source on clickhouse-local whose registry, grants and label settings hold `rows`,
    and whose export raises `_Written` once past every check: its client."""
    from server.cli import instance_export as exp
    from server.core import ch as ch_module

    setup = [
        ddl("erasure_requests"),
        ddl("storage_authority"),
        "INSERT INTO loom.storage_authority (authority, epoch, deployment_id) "
        "VALUES ('clickhouse', 1, 'src')",
        ddl("namespaces"),
        ddl("namespace_grants"),
        ddl("namespace_label_settings"),
        # the tables an export with no setting reads before its first section
        ddl("memory"),
        ddl("documents"),
        ddl("memory_refusals"),
        # What the refusal of a deletion a legal hold kept back, or of a copy a person
        # erasure left unjudged, reads.
        *(ddl(t) for t in ("document_removals", "erasure_hold_waits", "speaker_outside_rows")),
        *rows,
    ]

    class Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            return run(setup, sql, params)

        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            return next(iter(run(setup, sql, params)), None)

    async def stream_rows(ch: Any, sql: str, params: Any, **_: Any) -> Any:
        for r in run(setup, sql, params):
            yield r

    async def written(*_a: Any) -> Any:
        raise _Written

    monkeypatch.setattr(ch_module, "get_client", Local)
    monkeypatch.setattr(exp, "stream_rows", stream_rows)
    monkeypatch.setattr(exp, "_identity_sections", written)  # past every check
    return Local()


@_LOCAL
@pytest.mark.label_state
@pytest.mark.parametrize(
    ("setting", "refused"),
    [("default_label", "['hr']"), ("working_for", "['bot:triage']"), ("declassify_role", None)],
)
async def test_an_instance_export_refuses_a_namespace_with_label_settings_and_writes_nothing(
    setting: str, refused: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The bundle carries no label setting: on the target the namespace would read as one
    # with none, served to every reader. A row at the defaults sets nothing.
    from server.cli import instance_export as exp
    from server.cli.instance_bundle import TransferRefused

    value = refused or "'admin'"
    client = _label_settings_export(
        monkeypatch,
        [
            "INSERT INTO loom.namespaces (org, namespace) "
            "VALUES ('acme', 'notes'), ('acme', 'team')",
            f"INSERT INTO loom.namespace_label_settings (org, namespace, {setting}, version) "
            f"VALUES ('acme', 'team', {value}, 1)",
        ],
    )
    out = tmp_path / "bundle"
    if refused is None:
        with pytest.raises(_Written):
            await exp.export(client, orgs=["acme"], namespaces=None, out=out)
        return
    match = (
        "^"
        + re.escape(
            "acme/team holds label settings, which a bundle of this release does not carry. "
            "Export any others by name (--namespace, or namespaces in instance.export) and "
            "leave this namespace on the source."
        )
        + "$"
    )
    with pytest.raises(TransferRefused, match=match):
        await exp.export(client, orgs=["acme"], namespaces=None, out=out)
    assert not out.exists()


# Account `alice`, with label settings, owns `team` and holds a grant on `notes`; `bob`,
# no account, owns `notes` and `wiki`.
_ALICE_WITH_SETTINGS = [
    "INSERT INTO loom.namespaces (org, namespace, owner_email, password_hash) VALUES "
    "('acme', 'alice', 'alice', 'h'), ('acme', 'notes', 'bob', ''), "
    "('acme', 'team', 'alice', ''), ('acme', 'wiki', 'bob', '')",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role) VALUES "
    "('acme', 'notes', 'alice', 'reader')",
    "INSERT INTO loom.namespace_label_settings (org, namespace, working_for, version) "
    "VALUES ('acme', 'alice', ['bot:triage'], 1)",
]
_HELD = "acme/alice holds label settings, which a bundle of this release does not carry"
_OTHERS = "Export any others by name (--namespace, or namespaces in instance.export) and leave"


@_LOCAL
@pytest.mark.label_state
@pytest.mark.parametrize(
    ("named", "leave"),
    [
        (["notes", "team", "wiki"], "these 2 namespaces on the source: acme/notes, acme/team"),
        (["notes", "wiki"], "this namespace on the source: acme/notes"),
    ],
)
async def test_an_account_brought_for_its_grant_names_the_namespaces_that_bring_it(
    named: list[str], leave: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account that a named namespace brings, as its owner or for a grant on it, lands
    with no label setting either, and every export that names such a namespace brings it:
    the refusal counts and names those namespaces to leave on the source. A named
    namespace that brings no such account exports."""
    from server.cli import instance_export as exp
    from server.cli.instance_bundle import TransferRefused

    client = _label_settings_export(monkeypatch, _ALICE_WITH_SETTINGS)
    out = tmp_path / "bundle"
    match = (
        "^"
        + re.escape(
            f"{_HELD}, and the export brings that account because it owns or holds a grant "
            f"on a namespace to export. {_OTHERS} {leave}."
        )
        + "$"
    )
    with pytest.raises(TransferRefused, match=match):
        await exp.export(client, orgs=["acme"], namespaces=named, out=out)
    assert not out.exists()
    with pytest.raises(_Written):
        await exp.export(client, orgs=["acme"], namespaces=["wiki"], out=out)


@_LOCAL
@pytest.mark.label_state
@pytest.mark.parametrize(
    ("rows", "named", "refused"),
    [
        (
            _ALICE_WITH_SETTINGS,
            None,
            f"{_HELD}, and an export brings that account with any namespace it owns or holds "
            f"a grant on. {_OTHERS} these 3 namespaces on the source: acme/alice, acme/notes, "
            "acme/team.",
        ),
        (
            _ALICE_WITH_SETTINGS,
            ["alice", "team", "wiki"],
            f"{_HELD}, and an export brings that account with any namespace it owns or holds "
            f"a grant on. {_OTHERS} these 2 namespaces on the source: acme/alice, acme/team.",
        ),
        (
            [
                "INSERT INTO loom.namespaces (org, namespace, owner_email, password_hash) "
                "VALUES ('acme', 'alice', 'alice', 'h'), ('acme', 'wiki', 'bob', '')",
                _ALICE_WITH_SETTINGS[2],
            ],
            None,
            f"{_HELD}. {_OTHERS} this namespace on the source.",
        ),
    ],
)
async def test_an_account_whose_content_moves_names_itself_and_the_namespaces_that_bring_it(
    rows: list[str],
    named: list[str] | None,
    refused: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An export that carries the account's own content, of the whole org or naming the
    account, refuses for its label settings. Leaving the account alone on the source would
    not do while an export of the others still brings it for a namespace it owns or holds a
    grant on: the refusal names the account with those namespaces, and an account that no
    other namespace brings alone. An export of the rest exports."""
    from server.cli import instance_export as exp
    from server.cli.instance_bundle import TransferRefused

    client = _label_settings_export(monkeypatch, rows)
    out = tmp_path / "bundle"
    with pytest.raises(TransferRefused, match="^" + re.escape(refused) + "$"):
        await exp.export(client, orgs=["acme"], namespaces=named, out=out)
    assert not out.exists()
    with pytest.raises(_Written):
        await exp.export(client, orgs=["acme"], namespaces=["wiki"], out=out)


# --- the rewrites that read the row they carry from ----------------------------------


@_LOCAL
async def test_a_profile_reembed_stub_keeps_the_label_of_the_section_it_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import profile_search

    kept = await _stored(tmp_path, memory_type="profile", value='{"timezone":"Paris"}')
    stubs = _embedding_inserts(monkeypatch, mr)
    monkeypatch.setattr("server.embedding.get_embedder", _Embedder)
    assert await profile_search.reembed_after_write("o", _KEY[1:], ch=kept) == 1
    (stub,) = stubs
    assert _labels(stub, label_scope.DEPENDENT_COLUMNS) == DEPENDENT


@_LOCAL
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_rollback_keeps_the_label_of_the_version_it_reinstates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import namespace_rollback as rb
    from server.memory.domain.rollback import RollbackAction, RollbackPlan

    kept = await _stored(tmp_path)
    planned: list[Any] = []

    async def write(batch: list[Any], **_k: Any) -> None:
        planned.extend(batch)

    monkeypatch.setattr(rb, "_write", write)
    monkeypatch.setattr("server.embedding.get_embedder", _Embedder)
    action = RollbackAction(
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        action="reinstate",
        version_from=6,
        version_to=5,
    )
    plan = RollbackPlan(reinstate=[action], remove=[])
    checked = await rb.refuse_before_writes("o", [("n", plan)], applied_at=NOW, ch=kept)
    await rb.apply_rollback(
        "o", "n", plan, applied_at=NOW, ch=kept, applied=rb.Applied(), checked=checked
    )
    (reinstated,) = planned
    assert _labels(reinstated.row) == LABEL
    assert _labels(reinstated.stub, label_scope.DEPENDENT_COLUMNS) == DEPENDENT


@_LOCAL
async def test_a_restored_search_row_keeps_the_label_of_the_head_it_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from server.memory.app import restore

    kept = await _stored(tmp_path, tombstoned_at=NOW)
    written = _embedding_inserts(monkeypatch, mr)
    org, namespace, agent, user_id, session_id, memory_key = _KEY
    request = SimpleNamespace(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
    )
    await restore._restore_embedding_mirror(
        kept, request, await _head(kept), "semantic", version=6, status="active"
    )
    (row,) = written
    assert _labels(row, label_scope.DEPENDENT_COLUMNS) == DEPENDENT


@_LOCAL
async def test_an_updates_search_row_keeps_the_label_of_the_row_it_revises(
    tmp_path: Path,
) -> None:
    from server.memory.app import update

    existing = await _head(await _stored(tmp_path))
    version = mr.build_memory_version_row(existing, value='"Alice lives in Lyon"', version=6)
    row = update._update_embedding_row(
        existing, version, _Embedder(), [0.0, 1.0], [], has_key=False
    )
    assert _labels(row, label_scope.DEPENDENT_COLUMNS) == DEPENDENT


@_LOCAL
async def test_the_embedding_workers_fill_and_tombstone_keep_the_stubs_label(
    tmp_path: Path,
) -> None:
    from server.memory.workers import embedding as worker

    kept = await _stored(tmp_path)
    org, namespace, agent, user_id, session_id, memory_key = _KEY
    stub = {
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": memory_key,
        "memory_type": "semantic",
        "scope": "private",
        "content_excerpt": "Alice lives in Paris",
        # Another model's stub: the fill is a new row, and the stub is tombstoned.
        "embedding_model": "old",
        "embedding_dim": 0,
        "embedding": [0.0] * 3072,
        "memory_key_embedding": [0.0] * 3072,
        "version": 5,
        "created_at": NOW,
        **DEPENDENT,
    }
    await kept.insert("loom.memory_embeddings", [stub])
    (read,) = await mr.find_embedding_stubs(batch_size=10, max_attempts=3, exclude_orgs=(), ch=kept)
    rows = worker._replacement_rows(read, [0.0, 1.0], _Embedder(), [], NOW)
    assert [r["tombstoned_at"] is None for r in rows] == [True, False]
    assert all(_labels(r, label_scope.DEPENDENT_COLUMNS) == DEPENDENT for r in rows)


@_LOCAL
async def test_a_queued_stub_keeps_the_label_of_the_head_it_mirrors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import embeddings

    kept = await _stored(tmp_path)
    stubs = _embedding_inserts(monkeypatch, embeddings)
    heads = await mr.memory_mirror_rows_for_keys([_KEY], ch=kept)
    await mr.queue_heads_for_embedding(heads, embedding_model="m", ch=kept)
    (stub,) = stubs
    assert stub["embedding_dim"] == 0
    assert _labels(stub, label_scope.DEPENDENT_COLUMNS) == DEPENDENT


# --- documents and chunks ------------------------------------------------------------


def _doc(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "source_uri": "doc-a",
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Title",
        "content": "body",
        "version": 1,
        "ingested_at": NOW,
        **LABEL,
    }
    base.update(over)
    return DocumentRow(**base)


def test_a_document_version_keeps_the_label_through_new_text() -> None:
    doc = _doc()
    assert _labels(documents_repo.build_document_row(doc, version=2)) == LABEL
    rewritten = documents_repo.build_document_row(
        prior=doc, org="o", namespace="n", source_uri="doc-a", content="new", version=2
    )
    assert _labels(rewritten) == LABEL
    first = documents_repo.build_document_row(
        prior=None, org="o", namespace="n", source_uri="doc-b", content="c", version=1
    )
    assert _labels(first) == label_scope.head_defaults()


def _chunks(head: Any) -> list[dict[str, Any]]:
    from server.knowledge.domain.chunking import Chunk

    rows = chunks_repo.build_chunk_rows(
        org="o",
        namespace="n",
        source_uri="doc-a",
        title="Title",
        chunks=[Chunk(idx=0, text="body")],
        contexts=[""],
        embeddings=[[0.0, 1.0]],
        tags=[],
        metadata="{}",
        doc_version=2,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=2,
        now=NOW,
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": ""},
        head=head,
    )
    return [dict(r) for r in rows]


def test_a_chunk_takes_the_dependent_columns_of_the_document_it_is_cut_from() -> None:
    (row,) = _chunks(_doc())
    assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    (plain,) = _chunks(None)
    assert {c: plain[c] for c in DEPENDENT} == UNLABELLED


# --- records, briefs and reports ------------------------------------------------------


_RECORD = "00000000-0000-0000-0000-0000000000a1"


async def _record(kept: KeptCH) -> dict[str, Any]:
    (row,) = await kept.query_all("SELECT * FROM loom.memory_records FINAL")
    return dict(row)


@_LOCAL
async def test_a_record_close_and_restamp_carry_the_label_of_the_record_they_rewrite(
    tmp_path: Path,
) -> None:
    """Both copy the stored row column by column: run on the production table, every
    column lands in its own place, the label columns and the class it stores included."""
    kept = KeptCH(tmp_path, ddl("memory_records"))
    key = ("o", "n", "decision", "k")
    stored = {
        "record_id": _RECORD,
        "org": "o",
        "namespace": "n",
        "schema_name": "decision",
        "memory_key": "k",
        "identity_agent": "a",
        "record_json": '{"outcome": "Blue-green"}',
        "version": 2,
        "valid_at": NOW,
        "created_at": NOW,
        "updated_at": NOW,
        "source_class": "derived",
        **LABEL,
    }
    await kept.insert("loom.memory_records", [stored])

    await records.supersede_active_record(*key, close_at=NOW, version=3, now=NOW, ch=kept)
    closed = await _record(kept)
    assert (closed["status"], int(closed["version"]), closed["valid_to"]) == ("superseded", 3, NOW)
    assert (closed["identity_agent"], closed["record_json"]) == ("a", stored["record_json"])
    assert closed["source_class"] == "derived"
    assert _labels(closed) == LABEL

    said = NOW - timedelta(days=1)
    again = record_rewrites.Restamp('{"outcome": "Canary"}', "active", None, None, said)
    landed = await record_rewrites.restamp(
        *key, {_RECORD: again}, {_RECORD: 3}, version=4, now=NOW, whole=True, ch=kept
    )
    assert landed == {_RECORD}
    restamped = await _record(kept)
    assert (restamped["status"], int(restamped["version"])) == ("active", 4)
    assert (restamped["record_json"], restamped["valid_to"]) == (again.record_json, None)
    assert restamped["valid_at"] == said
    assert restamped["source_class"] == "derived"
    assert _labels(restamped) == LABEL


async def test_a_record_restamp_writes_its_field_rows_with_the_records_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.memory.app import records as record_app

    rid = "00000000-0000-0000-0000-0000000000a1"
    fields = [{"field_name": "outcome", "field_type": "string", "required": True}]
    stored_row = {
        "record_id": rid,
        "status": "active",
        "version": 2,
        "record_json": json.dumps({"outcome": "Blue-green"}),
        "valid_at": NOW,
        "valid_to": None,
        "tombstoned_at": None,
        **LABEL,
    }
    inserted: dict[str, list[dict[str, Any]]] = {}

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", fields, {str(f["field_name"]): f for f in fields}, ""

    async def stored(*_a: Any, **_k: Any) -> Any:
        held = record_rewrites.StoredRecord("active", 2, stored_row)
        return {rid: held}, {rid}, {}

    async def restamp(*args: Any, **_k: Any) -> set[str]:
        return set(args[4])

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            inserted.setdefault(table, []).extend(rows)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_rewrites, "stored", stored)
    monkeypatch.setattr(record_rewrites, "restamp", restamp)
    monkeypatch.setattr(record_app, "get_client", _Client)
    change = record_app.RecordChange({"outcome": "Canary first"})
    assert await record_app.restamp_records("o", "n", "decision", "k", {rid: change}) == 1
    (field,) = inserted["loom.memory_record_fields"]
    assert field["record_id"] == rid and _dependent(field) == DEPENDENT


def test_a_brief_save_keeps_the_label_and_a_new_brief_has_none() -> None:
    prev = session_briefs.build_brief_row(None, org="o", namespace="n", brief_key="b")
    assert _labels(prev) == label_scope.head_defaults()
    labelled = {**prev, **LABEL}
    nxt = session_briefs.build_brief_row(labelled, goal="g")
    assert _labels(nxt) == LABEL


def test_a_report_version_carries_the_label_in_clickhouse() -> None:
    blank = reports_app.blank_version("o", "n", "ann")
    assert _labels(blank) == label_scope.head_defaults()
    assert set(label_scope.HEAD_COLUMNS) <= set(report_rules.COLUMNS)
    assert not set(label_scope.HEAD_COLUMNS) & set(report_rules.PG_COLUMNS)


# --- rows derived from an item ---------------------------------------------------------


def test_a_link_and_a_derivation_record_copy_their_owner_heads_label() -> None:
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        DerivationCounts,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from server.knowledge.store import item_links

    removed = tuple(DEPENDENT["reach_removed"])
    owner = ItemRef(
        "o", "n", "kb://docs/a.md", 3, label_set_id=DEPENDENT["label_set_id"], reach_removed=removed
    )
    writer = Writer(actor="process:sync", source_class="derived")
    link = LinkAssertion(
        relation="cites",
        from_address="kb://docs/a.md",
        to_address="kb://docs/b.md",
        basis=Basis.DECLARED,
        authority=Authority.STRONG,
        asserter="field:owner",
    )
    record = item_links.derivation_row(
        owner,
        writer,
        content_sha256="0" * 64,
        profile_version=1,
        profile_digest="",
        state="current",
        counts=DerivationCounts(),
        version=1,
    )
    for row in (item_links.link_row(owner, link, writer, asserted_at=NOW, version=1), record):
        assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    plain = item_links.link_row(
        ItemRef("o", "n", "kb://docs/a.md", 3), link, writer, asserted_at=NOW, version=1
    )
    assert {c: plain[c] for c in DEPENDENT} == UNLABELLED


def test_the_link_ends_view_carries_the_label_columns_to_each_end() -> None:
    from tests.unit.schema_ddl import ddl

    view = ddl("item_link_ends_mv")
    select = view.split("AS SELECT", 1)[1]
    for column in label_scope.DEPENDENT_COLUMNS:
        assert f"    {column}" in select, column


def test_a_facet_row_copies_its_owner_heads_label() -> None:
    from server.knowledge.domain.facets import FacetValue
    from server.knowledge.domain.item_links import ItemRef, Writer
    from server.knowledge.store import document_facets

    assert set(label_scope.DEPENDENT_COLUMNS) <= set(document_facets.COLUMNS)
    removed = tuple(DEPENDENT["reach_removed"])
    owner = ItemRef(
        "o", "n", "kb://docs/a.md", 3, label_set_id=DEPENDENT["label_set_id"], reach_removed=removed
    )
    writer = Writer(actor="process:sync", source_class="derived")
    value = FacetValue(field="team", value="billing", type="keyword", rule_id="r1")
    row = document_facets.facet_row(owner, writer, value, version=1)
    assert tuple(row) == document_facets.COLUMNS
    assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    plain = document_facets.facet_row(
        ItemRef("o", "n", "kb://docs/a.md", 3), writer, value, version=1
    )
    assert {c: plain[c] for c in DEPENDENT} == UNLABELLED
