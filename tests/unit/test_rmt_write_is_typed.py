"""The ReplacingMergeTree write is typed.

`insert_memory_versions` refuses a loom.memory row that is not a full
version row; MEMORY_PERSISTED_COLS equals the schema's column list (and the
append-only mirror's); every loom.memory write in server/ goes through
`insert_memory_versions` (a raw `ch.insert("loom.memory", …)` site is
allow-listed here with a reason) and every loom.shared and
loom.memory_embeddings insert reaches its builder; the team move's search
document, which its caller builds, equals the team row on every column both
hold; a restored row equals its source on every column except the identity
overrides; a copy carries the source's facets and resets its lifecycle, carries
an expiry that anonymizes its source and starts a sensitive row's retention
window. CH-free."""

from __future__ import annotations

import ast
import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.retention_stamps import STAMP_COLUMNS
from server.memory import store as mr

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# the typed insert
# ---------------------------------------------------------------------------


def _full_row(**over: Any) -> dict[str, Any]:
    row = dict.fromkeys(mr.MEMORY_PERSISTED_COLS, None)
    row.update({"org": "o", "namespace": "n", "memory_key": "k", "version": 1})
    row.update(over)
    return row


class _CH:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def query_all(self, sql, params=None):
        return []

    async def insert(self, table, rows, settings=None):
        self.inserted.append((table, rows, settings))


def test_insert_memory_versions_refuses_a_row_missing_a_persisted_column() -> None:
    row = _full_row()
    del row["sensitivity"]
    with pytest.raises(ValueError, match=r"missing=\['sensitivity'\]"):
        mr.check_memory_rows([row])
    ch = _CH()
    with pytest.raises(ValueError, match="'k'"):
        asyncio.run(mr.insert_memory_versions([row], ch=ch))
    assert ch.inserted == []  # nothing lands when one row is short


def test_insert_memory_versions_refuses_an_unknown_column_and_writes_a_full_row_committed() -> None:
    with pytest.raises(ValueError, match=r"unknown=\['sensitivty'\]"):
        mr.check_memory_rows([_full_row(sensitivty="high")])
    ch = _CH()
    n = asyncio.run(mr.insert_memory_versions([_full_row(), _full_row(memory_key="k2")], ch=ch))
    assert n == 2
    ((table, rows, settings),) = ch.inserted
    assert table == "loom.memory" and len(rows) == 2
    assert settings == {
        "async_insert": 0,
        "wait_for_async_insert": 1,
        # a retried block lands once in the tables the views of loom.memory fill
        "deduplicate_blocks_in_dependent_materialized_views": 1,
    }
    assert asyncio.run(mr.insert_memory_versions([], ch=_CH())) == 0


# ---------------------------------------------------------------------------
# the column set is the schema's
# ---------------------------------------------------------------------------


def _schema_columns(table: str) -> list[str]:
    text = (ROOT / "schemas" / "schema.sql").read_text()
    m = re.search(
        rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\n\((.*?)\n\)\nENGINE", text, re.S
    )
    assert m, table
    # A MATERIALIZED column is the table's own (`value_preview`,
    # `value_len`) — no writer carries it, so it is not a
    # persisted column here; nor are the retention stamps, which ch.insert sets.
    return [
        name
        for name, rest in re.findall(r"(?m)^\s{4}`(\w+)`(.*)$", m.group(1))
        if " MATERIALIZED " not in rest and name not in STAMP_COLUMNS
    ]


def test_memory_persisted_cols_equal_the_schema_and_the_versions_mirror() -> None:
    memory = _schema_columns("loom.memory")
    versions = _schema_columns("loom.memory_versions")
    assert len(memory) == 76
    assert set(mr.MEMORY_PERSISTED_COLS) == set(memory), set(mr.MEMORY_PERSISTED_COLS) ^ set(memory)
    assert set(versions) == set(memory), set(versions) ^ set(memory)
    assert len(set(mr.MEMORY_PERSISTED_COLS)) == len(mr.MEMORY_PERSISTED_COLS)
    # MemoryRow carries every column the builder reads
    assert set(mr.MEMORY_PERSISTED_COLS) <= set(mr.MemoryRow.model_fields)


# ---------------------------------------------------------------------------
# AST lint: every loom.memory / loom.shared insert reaches the builder
# ---------------------------------------------------------------------------

_BUILDER_NAMES = {
    "build_memory_version_row",
    "insert_memory_versions",
    "MEMORY_PERSISTED_COLS",
    # loom.shared's own column set, checked by `shared_repo.insert_shared_row`
    "SHARED_PERSISTED_COLS",
}
# The one raw loom.memory insert: the checked funnel itself.
_MEMORY_FUNNEL = ("server/memory/store/inserts.py", "insert_memory_versions")


def _names_in(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            found.add(n.id)
        elif isinstance(n, ast.Attribute):
            found.add(n.attr)
    return found


def _reaches(
    fn: ast.AST, funcs: dict[str, ast.AST], seen: set[str], builders: set[str] = _BUILDER_NAMES
) -> bool:
    """The function names a builder, or calls a same-module function that does."""
    names = _names_in(fn)
    if names & builders:
        return True
    for callee in names & set(funcs):
        if callee not in seen:
            seen.add(callee)
            if _reaches(funcs[callee], funcs, seen, builders):
                return True
    return False


def _is_memory_insert(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "insert"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value in ("loom.memory", "loom.shared")
    )


def _sites_in(path: Path) -> list[tuple[str, str, str, bool]]:
    src = path.read_text()
    if '"loom.memory"' not in src and '"loom.shared"' not in src:
        return []
    tree = ast.parse(src)
    funcs: dict[str, ast.AST] = {
        n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    out: list[tuple[str, str, str, bool]] = []
    stack: list[tuple[ast.AST, ast.AST | None]] = [(tree, None)]
    while stack:
        node, fn = stack.pop()
        if _is_memory_insert(node):
            ok = bool(fn is not None and _reaches(fn, funcs, {getattr(fn, "name", "")}))
            table = node.args[0].value  # type: ignore[attr-defined]
            out.append((str(path.relative_to(ROOT)), getattr(fn, "name", "<module>"), table, ok))
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            stack.append((child, inner))
    return out


def _insert_sites() -> list[tuple[str, str, str, bool]]:
    """(relative file, enclosing function, table, reaches_builder) for every
    `.insert("loom.memory"|"loom.shared", …)` under server/."""
    out: list[tuple[str, str, str, bool]] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        out.extend(_sites_in(path))
    return out


def test_every_loom_memory_write_goes_through_the_checked_funnel() -> None:
    sites = _insert_sites()
    raw = {(f, fn) for f, fn, table, _ in sites if table == "loom.memory"}
    assert _MEMORY_FUNNEL in raw, sites
    outside = sorted(raw - {_MEMORY_FUNNEL})
    assert not outside, (
        "raw loom.memory inserts outside store/inserts.insert_memory_versions; route them "
        f"through it (it checks every row carries MEMORY_PERSISTED_COLS): {outside}"
    )


def test_every_loom_shared_insert_reaches_its_builder() -> None:
    shared = [(f, fn, ok) for f, fn, table, ok in _insert_sites() if table == "loom.shared"]
    assert shared, "no loom.shared insert found: the scan is broken"
    assert all(ok for _, _, ok in shared), shared


# ---------------------------------------------------------------------------
# AST lint: every memory_embeddings write is a builder row
# ---------------------------------------------------------------------------

# search_document_row builds its row with build_embedding_row.
_EMBEDDING_BUILDER_NAMES = {
    "build_embedding_row",
    "EMBEDDING_PERSISTED_COLS",
    "search_document_row",
}
# (file, function) → why its rows are builder rows the lint cannot see.
_EMBEDDING_ALLOW: dict[tuple[str, str], str] = {
    # The funnel every other write goes through: it inserts what it is handed.
    ("server/memory/store/inserts.py", "insert_embedding_rows"): "the funnel",
    ("server/memory/store/lifecycle.py", "insert_documented_versions"): (
        "inserts the documents its caller built (period_digest.build_period_memory_rows, "
        "with build_embedding_row)"
    ),
    ("server/memory/app/move_to_team.py", "_index"): (
        "_judged builds the document through copy_ops.search_document (search_document_row) "
        "and _publish_row hands it to _index"
    ),
    ("server/memory/app/set_commit.py", "_insert_embedding"): (
        "_insert_row_and_vector inserts the row its caller built with search_document_row"
    ),
    ("server/memory/app/set_commit.py", "_insert_stub"): (
        "set_after_answer._document_stub builds the stub with search_document_row, and "
        "_land_plain_clickhouse and set_after_answer._cover_hidden_head hand it over"
    ),
    ("server/memory/app/bulk_set.py", "_insert_batch"): (
        "bulk_set's embed phase builds each row with build_embedding_row into "
        "_BulkWriteState.embedding_rows; _insert_batch only inserts them"
    ),
    ("server/memory/app/update.py", "_insert_revision"): (
        "_write_revision builds emb_rows with _update_embedding_row (build_embedding_row) "
        "and hands them over"
    ),
    ("server/memory/app/consolidate.py", "_write_summary_vector"): (
        "_write_canonical builds the row with _canonical_embedding_row (build_embedding_row) "
        "and hands it over"
    ),
    ("server/memory/app/namespace_rollback.py", "_follow_ups"): (
        "apply_rollback builds each stub with build_embedding_row (_stub); _write's nested "
        "follow-up inserts them under the commit's lease"
    ),
    ("server/memory/app/decision_moves.py", "_copy_search"): (
        "inserts the key's search documents as `decision_moves.embedding_rows` read them, "
        "every column, with only the namespace replaced"
    ),
    ("server/memory/workers/embedding.py", "_insert"): (
        "run_pass hands it the pass's rows, each built with build_embedding_row (its retry "
        "stubs, _replacement_rows, _stubs_still_served); _insert only sends them, a "
        "namespace at a time when an erasure holds a scope"
    ),
    ("server/memory/workers/embedding.py", "_insert_sessions"): (
        "_insert hands it one namespace's rows of those, which it sends a session at a "
        "time when an unfinished erasure holds part of the namespace"
    ),
}


def _is_embedding_write(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if (
        isinstance(f, ast.Attribute)
        and f.attr == "insert"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "loom.memory_embeddings"
    ):
        return True
    return (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")) == (
        "insert_embedding_rows"
    )


def _embedding_write_sites() -> list[tuple[str, str, bool]]:
    """(file, innermost function, reaches_builder) for every direct
    `.insert("loom.memory_embeddings", …)` and every `insert_embedding_rows(…)`
    call under server/. A nested writer counts as reaching the builder when a
    function enclosing it does: the rows are built there and inserted inside."""
    out: list[tuple[str, str, bool]] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        src = path.read_text()
        if "memory_embeddings" not in src and "insert_embedding_rows" not in src:
            continue
        tree = ast.parse(src)
        funcs: dict[str, ast.AST] = {
            n.name: n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        }

        stack: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(tree, ())]
        while stack:
            node, chain = stack.pop()
            if _is_embedding_write(node):
                ok = any(
                    _reaches(fn, funcs, {getattr(fn, "name", "")}, _EMBEDDING_BUILDER_NAMES)
                    for fn in chain
                )
                name = getattr(chain[-1], "name", "<module>") if chain else "<module>"
                out.append((str(path.relative_to(ROOT)), name, ok))
            for child in ast.iter_child_nodes(node):
                is_fn = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
                stack.append((child, (*chain, child) if is_fn else chain))
    return out


def test_every_embedding_write_reaches_the_embedding_builder() -> None:
    sites = _embedding_write_sites()
    assert len(sites) >= 20, sites
    bypass = {(f, fn) for f, fn, ok in sites if not ok}
    unexplained = sorted(bypass - set(_EMBEDDING_ALLOW))
    assert not unexplained, (
        "loom.memory_embeddings writes whose rows are not built by build_embedding_row "
        f"(an omitted column is served as its DDL default under FINAL): {unexplained}"
    )
    assert not sorted(set(_EMBEDDING_ALLOW) - bypass), "stale allow-list entry"


async def test_team_move_indexes_a_complete_search_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allow entry for `move_to_team._index` is taken on trust by the lint above: the
    document `_judged` builds and `_index` inserts carries the team row's value of every
    column both hold, the note's expiry and kept dates among them, so none is served as its
    default under FINAL."""
    from server.memory.app import copy_ops, move_to_team

    note = _every_column_row().model_copy(
        update={"memory_type": "semantic", "sensitivity": "normal"}
    )
    to = move_to_team.PrivateReach(
        home=note.namespace, team="team", person=note.user_id, org=note.org
    )
    row = move_to_team._team_row(note, to, "team-key")
    monkeypatch.setattr(copy_ops, "get_embedder", lambda: SimpleNamespace(dim=2, model_name="test"))
    monkeypatch.setattr(copy_ops.codes_state, "refuse_width", AsyncMock())
    monkeypatch.setattr(
        copy_ops, "document_vectors", AsyncMock(return_value=[[1.0, 0.0], [0.0, 1.0]])
    )
    canonical = "22222222-2222-2222-2222-222222222222"
    duplicate = move_to_team.ConflictResult(
        verdict="duplicate", peers=[], duplicate_of_id=canonical
    )
    monkeypatch.setattr(move_to_team, "row_verdict", AsyncMock(return_value=duplicate))
    monkeypatch.setattr(move_to_team.pg, "enabled", lambda: False)
    insert = AsyncMock()
    monkeypatch.setattr(move_to_team.memory_repo, "insert_embedding_rows", insert)
    monkeypatch.setattr(move_to_team.after_write, "index_late_rows", lambda *a, **kw: None)
    config: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    config.set_result(SimpleNamespace(policy=None))

    _, document, _ = await move_to_team._judged(row, note, config)
    assert document is not None
    await move_to_team._index(row, document, ch=_CH())

    insert.assert_awaited_once()
    [sent] = insert.await_args.args[0]
    assert set(sent) == set(mr.EMBEDDING_PERSISTED_COLS)
    both = set(mr.EMBEDDING_PERSISTED_COLS) & set(row)
    assert {c for c in both if sent[c] != row[c]} == set()
    assert sent["embedding"] == [1.0, 0.0]
    assert sent["scope"] == "private"
    assert (sent["namespace"], sent["memory_key"]) == (to.team, "team-key")
    assert (sent["status"], row["status"]) == ("duplicate", "duplicate")


def test_embedding_persisted_cols_equal_the_schema() -> None:
    cols = _schema_columns("loom.memory_embeddings")
    assert set(mr.EMBEDDING_PERSISTED_COLS) == set(cols), set(mr.EMBEDDING_PERSISTED_COLS) ^ set(
        cols
    )


# ---------------------------------------------------------------------------
# restore round-trip and the copy
# ---------------------------------------------------------------------------


def _every_column_row() -> mr.MemoryRow:
    t = datetime(2026, 1, 2, 3, 4, 5)
    return mr.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="src-org",
        namespace="src-ns",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key="k",
        memory_type="preference",
        value={"x": 1},
        confidence=0.7,
        version=5,
        pinned=True,
        created_at=t,
        updated_at=datetime(2026, 1, 3),
        expires_at=datetime(2027, 1, 1),
        tombstoned_at=None,
        valid_at=datetime(2025, 12, 1),
        valid_to=datetime(2026, 6, 1),
        invalid_at=datetime(2026, 5, 1),
        char_limit=500,
        run_id="r",
        source_trace="trace",
        tags=["t1"],
        entities=["e1"],
        status="conflicted",
        content_sha256="ab" * 32,
        capture_origin="codex",
        capture_sha256="ab" * 32,
        recall_count=3,
        last_recalled_at=t,
        value_json='{"x":1}',
        redacted_at=None,
        redaction_reason="",
        conflict_with=["66666666-6666-6666-6666-666666666666"],
        duplicate_of="77777777-7777-7777-7777-777777777777",
        evidence_count=4,
        cross_promoted_from_memory_id="",
        cross_promoted_from_namespace="",
        superseded_by="sup",
        rejection_reason="rej",
        temporal_anchor=datetime(2025, 11, 1),
        temporal_confidence=0.4,
        reinforcement_count=6,
        last_reinforced_at=t,
        mentioned_at=t,
        source_resource_id="res",
        verified_by="human:alice",
        verified_at=t,
        sensitivity="high",
        verified_sha256="cd" * 32,
        grounding="quoted",
        evidence="the quote",
        actor="human:bob",
        source_class="asserted",
        lock_mode="hard",
        lock_reason="frozen",
        lock_until=datetime(2030, 1, 1),
        locked_by="human:bob",
        locked_at=t,
        on_expire="demote",
        expire_reason="stale",
        files=["a.py"],
        concepts=["Foo"],
    )


def test_a_restored_row_equals_its_source_on_every_column_except_the_identity_overrides() -> None:
    from server.identity.app.namespace_snapshot import snapshot_memory_row
    from server.memory.app.snapshot_rows import (
        RESTORE_IDENTITY_OVERRIDES,
        RestoredRow,
        restore_rows,
    )

    src = _every_column_row()
    source_row = mr.build_memory_version_row(src)  # the loom.memory row as CH would return it
    payload_row = snapshot_memory_row(source_row)
    (restored,) = restore_rows(
        [RestoredRow.as_sent(payload_row)],
        org="dst-org",
        target_namespace="dst-ns",
        rebind_agent=None,
        version_base=99,
        actor="process:restore",
    )
    assert set(restored) == set(mr.MEMORY_PERSISTED_COLS)
    diff = {c for c in mr.MEMORY_PERSISTED_COLS if restored[c] != source_row[c]}
    assert diff <= RESTORE_IDENTITY_OVERRIDES, sorted(diff - RESTORE_IDENTITY_OVERRIDES)
    assert restored["created_at"] == src.created_at  # never the restore time
    assert restored["temporal_anchor"] == src.temporal_anchor and restored["sensitivity"] == "high"
    assert restored["status"] == "conflicted" and restored["concepts"] == ["Foo"]
    assert restored["lock_mode"] == "hard" and restored["files"] == ["a.py"]
    assert restored["org"] == "dst-org" and restored["namespace"] == "dst-ns"
    assert restored["version"] == 99 and restored["source_class"] == "imported"
    assert restored["actor"] == "process:restore" and restored["tombstoned_at"] is None
    mr.check_memory_rows([restored])


def test_an_older_payload_restores_with_the_model_defaults_and_a_fresh_created_at() -> None:
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app.snapshot_rows import RestoredRow, restore_rows

    old = _SnapshotMemoryRow(
        memory_id="44444444-4444-4444-4444-444444444444",
        agent="a",
        user_id="-",
        session_id="-",
        run_id="-",
        memory_key="k",
        memory_type="semantic",
        value='"v"',
        confidence=1.0,
        source_trace="",
        pinned=False,
    )
    before = datetime.now(UTC).replace(tzinfo=None)
    (row,) = restore_rows(
        [RestoredRow.as_sent(old)],
        org="o",
        target_namespace="n",
        rebind_agent="b",
        version_base=1,
        actor="",
    )
    assert row["created_at"] >= before.replace(microsecond=0) and row["agent"] == "b"
    assert row["status"] == "active" and row["sensitivity"] == "" and row["value"] == '"v"'
    assert row["content_sha256"] == "0" and row["actor"] == ""
    mr.check_memory_rows([row])


_EXPIRY = ("expires_at", "on_expire", "expire_reason")
_COPIED_AT = datetime(2026, 9, 15, 12, 0, 0)
_AHEAD = _COPIED_AT + timedelta(days=7)
_NO_EXPIRY: dict[str, Any] = {"expires_at": None, "on_expire": "", "expire_reason": ""}


def test_a_copy_carries_the_facets_and_attestation_and_resets_the_lifecycle() -> None:
    from server.memory.app.copy_ops import _COPY_RESETS, copied_memory_row

    src = _every_column_row()
    now = datetime(2026, 9, 15, 12, 0, 0)
    row = copied_memory_row(
        src,
        org="src-org",
        namespace="dst-ns",
        agent="b",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='{"x": 1}',
        from_memory_id=src.memory_id,
        from_namespace="src-ns",
        actor="human:carol",
        now=now,
    )
    mr.check_memory_rows([row])
    carried = (
        "tags",
        "entities",
        "files",
        "concepts",
        "valid_at",
        "valid_to",
        "temporal_anchor",
        "temporal_confidence",
        "sensitivity",
        "grounding",
        "evidence",
        "char_limit",
        "mentioned_at",
        "content_sha256",
        "verified_by",
        "verified_at",
        "verified_sha256",
        "memory_type",
        "confidence",
        "source_trace",
        "source_resource_id",
    )
    for c in carried:
        assert row[c] == mr.build_memory_version_row(src)[c], c
    for c, v in _COPY_RESETS.items():
        assert row[c] == v, c
    # The source's expiry demotes it, so the copy carries none.
    assert [row[c] for c in _EXPIRY] == [None, "", ""]
    assert row["created_at"] == row["updated_at"] == row["last_reinforced_at"] == now
    assert row["cross_promoted_from_memory_id"] == src.memory_id
    assert row["cross_promoted_from_namespace"] == "src-ns" and row["namespace"] == "dst-ns"
    assert row["memory_key"] == "k2" and row["version"] == 7 and row["actor"] == "human:carol"
    # a copy of a zero-uuid lineage lands NULL, not the zero uuid
    row2 = copied_memory_row(
        src,
        org="o",
        namespace="n",
        agent="b",
        memory_key="k",
        memory_id="m",
        version=1,
        value="v",
        from_memory_id=mr.ZERO_UUID,
        from_namespace="n",
        actor="",
        now=now,
    )
    assert row2["cross_promoted_from_memory_id"] is None
    # A copy a rule's run proposes is a full row too: a proposal under the run's trace,
    # with every other reset as a copy by hand has it.
    row3 = copied_memory_row(
        src,
        org="src-org",
        namespace="dst-ns",
        agent="-",
        memory_key="k2",
        memory_id="33333333-3333-3333-3333-333333333333",
        version=8,
        value='{"x": 1}',
        from_memory_id=src.memory_id,
        from_namespace="src-ns",
        actor="human:carol",
        now=now,
        proposed=True,
        origin="copy_rule:runbooks@2",
    )
    mr.check_memory_rows([row3])
    assert (row3["status"], row3["requires_review"]) == ("proposed", 1)
    assert row3["source_trace"] == "copy_rule:runbooks@2"
    differs = {"status", "requires_review", "source_trace", "agent", "memory_id", "version"}
    assert {c for c in row if row[c] != row3[c]} == differs


def _expiring(on_expire: str, **over: Any) -> mr.MemoryRow:
    """A source row whose expiry is ahead of `_COPIED_AT` and does `on_expire`."""
    stored = {"expires_at": _AHEAD, "on_expire": on_expire, "expire_reason": "task done"}
    return _every_column_row().model_copy(update={**stored, **over})


def _copy_of(src: mr.MemoryRow, *, proposed: bool = False) -> dict[str, Any]:
    """The copy of `src` into another namespace, written at `_COPIED_AT`, as a copy by
    hand builds it or, with `proposed`, a copy rule's run."""
    from server.memory.app.copy_ops import copied_memory_row

    row = copied_memory_row(
        src,
        org="src-org",
        namespace="dst-ns",
        agent="-",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='{"x": 1}',
        from_memory_id=src.memory_id,
        from_namespace="src-ns",
        actor="human:carol",
        now=_COPIED_AT,
        proposed=proposed,
    )
    mr.check_memory_rows([row])
    return row


def _sensitive_retention(monkeypatch: pytest.MonkeyPatch, days: int, action: str) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_sensitive_retention_days", days)
    monkeypatch.setattr(settings, "memory_sensitive_on_expire", action)


@pytest.mark.parametrize("proposed", [False, True], ids=["by_hand", "proposal"])
def test_a_copy_carries_an_expiry_that_anonymizes_its_source(proposed: bool) -> None:
    """Fails when the copy of a row whose expiry anonymizes it has no expiry, another
    action or no reason: the copy would keep the text that expiry removes."""
    row = _copy_of(_expiring("anonymize"), proposed=proposed)
    assert [row[c] for c in _EXPIRY] == [_AHEAD, "anonymize", "task done"]
    assert row["capture_demote_days"] is None
    # A blacklist sweep's marker stays on the sweep's tombstone.
    swept = _copy_of(_expiring("anonymize", expire_reason="blacklist.sweep:p1"), proposed=proposed)
    assert [swept[c] for c in _EXPIRY] == [_AHEAD, "anonymize", ""]


@pytest.mark.parametrize("on_expire", ["tombstone", "demote", ""])
def test_a_copy_carries_no_expiry_that_leaves_its_sources_text(on_expire: str) -> None:
    """An expiry that deletes or demotes the source is the source row's own: the copy has
    none, by hand and as a proposal."""
    for proposed in (False, True):
        row = _copy_of(_expiring(on_expire), proposed=proposed)
        assert [row[c] for c in _EXPIRY] == [None, "", ""]


def test_a_copy_of_a_row_with_an_action_and_no_expiry_stores_no_action() -> None:
    """A row can hold `on_expire` with no `expires_at`, which anonymizes nothing: the copy
    stores neither the action nor its reason."""
    row = _copy_of(_expiring("anonymize", expires_at=None))
    assert [row[c] for c in _EXPIRY] == [None, "", ""]


async def test_a_copys_search_document_carries_the_copys_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the search document of a copy that carries its source's expiry has none:
    a search would serve the copy after its row is hidden."""
    from server.memory.app import copy_ops

    src = _expiring("anonymize", memory_type="semantic", sensitivity="")
    row = _copy_of(src)
    monkeypatch.setattr(copy_ops, "get_embedder", lambda: SimpleNamespace(dim=2, model_name="test"))
    monkeypatch.setattr(copy_ops.codes_state, "refuse_width", AsyncMock())
    monkeypatch.setattr(
        copy_ops, "document_vectors", AsyncMock(return_value=[[1.0, 0.0], [0.0, 1.0]])
    )
    document = await copy_ops.search_document(row, src.value)
    assert document is not None
    assert (document["expires_at"], row["expires_at"]) == (_AHEAD, _AHEAD)


@pytest.mark.parametrize("proposed", [False, True], ids=["by_hand", "proposal"])
@pytest.mark.parametrize("action", ["tombstone", "demote", "anonymize"])
def test_a_sensitive_copy_that_carries_no_expiry_starts_its_retention_window(
    monkeypatch: pytest.MonkeyPatch, action: str, proposed: bool
) -> None:
    """With sensitive retention on, a `medium` or `high` copy that carries no expiry ends
    a window after it is written with the setting's action, as a memory.set of that text
    does. Fails when the copy of a row its window deletes or demotes has no end."""
    _sensitive_retention(monkeypatch, 30, action)
    window = [_COPIED_AT + timedelta(days=30), action, ""]
    for sensitivity in ("medium", "high"):
        for src in (
            _every_column_row().model_copy(update={**_NO_EXPIRY, "sensitivity": sensitivity}),
            _expiring("tombstone", sensitivity=sensitivity),
            _expiring("demote", sensitivity=sensitivity),
        ):
            row = _copy_of(src, proposed=proposed)
            assert [row[c] for c in _EXPIRY] == window, (sensitivity, src.on_expire)


@pytest.mark.parametrize("proposed", [False, True], ids=["by_hand", "proposal"])
def test_a_carried_expiry_keeps_its_action_and_is_never_moved_later(
    monkeypatch: pytest.MonkeyPatch, proposed: bool
) -> None:
    """The retention window leaves a carried end inside it alone and pulls a later one
    in; the copy anonymizes either way, whatever action the setting names."""
    _sensitive_retention(monkeypatch, 30, "tombstone")
    sooner = _copy_of(_expiring("anonymize", sensitivity="medium"), proposed=proposed)
    assert [sooner[c] for c in _EXPIRY] == [_AHEAD, "anonymize", "task done"]
    far = _COPIED_AT + timedelta(days=400)
    later = _copy_of(
        _expiring("anonymize", sensitivity="medium", expires_at=far), proposed=proposed
    )
    assert [later[c] for c in _EXPIRY] == [
        _COPIED_AT + timedelta(days=30),
        "anonymize",
        "task done",
    ]


def test_a_copy_starts_no_retention_window_with_the_setting_off_or_below_medium(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = {**_NO_EXPIRY, "sensitivity": "medium"}
    _sensitive_retention(monkeypatch, 0, "anonymize")
    row = _copy_of(_every_column_row().model_copy(update=plain))
    assert [row[c] for c in _EXPIRY] == [None, "", ""]
    _sensitive_retention(monkeypatch, 30, "anonymize")
    for sensitivity in ("", "low"):
        src = _every_column_row().model_copy(update={**plain, "sensitivity": sensitivity})
        for proposed in (False, True):
            row = _copy_of(src, proposed=proposed)
            assert [row[c] for c in _EXPIRY] == [None, "", ""], sensitivity


@pytest.mark.parametrize(
    "stored",
    [
        _NO_EXPIRY,
        {"expires_at": _AHEAD, "on_expire": "tombstone", "expire_reason": "stale"},
        {"expires_at": _AHEAD, "on_expire": "anonymize", "expire_reason": "task done"},
    ],
    ids=["none", "tombstone", "anonymize"],
)
def test_a_team_move_keeps_the_notes_own_expiry(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]
) -> None:
    """The team's memory ends when the note does, with the note's action and reason,
    whatever a copy into another namespace carries and whatever window the sensitive
    retention would start."""
    from server.memory.app import move_to_team

    _sensitive_retention(monkeypatch, 30, "demote")
    note = _every_column_row().model_copy(
        update={"memory_type": "semantic", "sensitivity": "medium", **stored}
    )
    to = move_to_team.PrivateReach(
        home=note.namespace, team="team", person=note.user_id, org=note.org
    )
    row = move_to_team._team_row(note, to, "team-key")
    assert {c: row[c] for c in _EXPIRY} == stored


def test_a_version_row_built_from_a_read_carries_every_column_the_read_returned() -> None:
    """The read → re-emit seam every builder caller crosses: a row as the
    full FINAL projection returns it, hydrated and rebuilt with no
    overrides, equals itself on every persisted column. A column the
    projection selects but `_hydrate` drops lands NULL on the next version
    row (a superseded row's `invalid_at`, say)."""
    stored = mr.build_memory_version_row(_every_column_row())
    read = {**stored, "value_text": stored["value"]}  # the projection's alias
    rebuilt = mr.build_memory_version_row(mr._hydrate(read))
    diff = {c for c in mr.MEMORY_PERSISTED_COLS if rebuilt[c] != stored[c]}
    assert not diff, sorted(diff)
    assert rebuilt["invalid_at"] == datetime(2026, 5, 1)


def test_the_full_projection_selects_every_persisted_column() -> None:
    projection = mr._MEMORY_FINAL_PROJECTION
    missing = [c for c in mr.MEMORY_PERSISTED_COLS if not re.search(rf"\b{c}\b", projection)]
    assert not missing, missing


def test_from_snapshot_takes_defaults_for_missing_columns_and_keeps_a_serialized_value() -> None:
    m = mr.MemoryRow.from_snapshot(
        {"memory_key": "k", "value": '"v"', "agent": "a"}, org="o", namespace="n"
    )
    assert m.value == '"v"' and m.status == "active" and m.user_id == "-" and m.version == 0
    assert m.value_text == '"v"'  # The payload's text is the stored bytes
    row = mr.build_memory_version_row(m)
    assert row["value"] == '"v"'  # a serialized payload is written verbatim
    assert set(row) == set(mr.MEMORY_PERSISTED_COLS)
