"""Op declarations for namespace.snapshot + namespace.restore + cost.summary.memory_key.

Lifecycle behavior (snapshot → restore → verify rows in target) is
covered by the live smoke against a running CH; these unit tests lock
in the wire shape so accidental breakages surface in CI.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


def test_snapshot_and_restore_ops_registered() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    assert "namespace.snapshot" in OPERATIONS_BY_NAME
    assert "namespace.restore" in OPERATIONS_BY_NAME


def test_restore_skips_namespace_authz() -> None:
    """Target namespace may not exist; transport must let the handler
    enforce the fresh-vs-existing precondition."""
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["namespace.restore"]
    assert op.skip_namespace_authz is True
    from server.operations.base import Role

    assert op.required_role == Role.VIEWER


def test_snapshot_op_is_admin() -> None:
    """Snapshot reads every row in a namespace — ADMIN gate, with the
    grants-table fallback letting existing namespace admins through."""
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["namespace.snapshot"]
    assert op.required_role == Role.ADMIN
    assert op.skip_namespace_authz is False
    assert op.audit is True


def test_cross_promote_op_registered() -> None:
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    assert "memory.cross_promote" in OPERATIONS_BY_NAME
    op = OPERATIONS_BY_NAME["memory.cross_promote"]
    # Operates across namespaces — transport gate would fail on the
    # namespace the caller's JWT doesn't already cover. Handler
    # enforces ADMIN on both source and target via grants lookup.
    assert op.skip_namespace_authz is True
    assert op.required_role == Role.VIEWER
    assert op.audit is True


def test_snapshot_carries_live_grants_only(monkeypatch) -> None:
    """A restore writes every payload grant active, so a pending join request
    in the snapshot would come back as a real grant."""
    import asyncio

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    class _CH:
        async def query_all(self, sql, params=None):
            if "loom.namespace_grants" not in sql:
                return []
            rows = [{"subject": "alice", "role": "admin", "granted_by": "op"}]
            if "status = 'active'" not in sql:
                rows.append({"subject": "mallory", "role": "admin", "granted_by": "mallory"})
            return rows

        async def query_one(self, sql, params=None):
            return None

        async def insert(self, *a, **k):
            return None

    async def _no_types(org, namespace):
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = asyncio.run(
        ns_handlers.handle_namespace_snapshot(NamespaceSnapshotInput(org="o", namespace="n"))
    )
    assert [g.subject for g in out.grants] == ["alice"]


def test_the_audit_tail_cuts_an_erasure_failure_an_older_build_wrote(monkeypatch) -> None:
    """The tail returns audit subjects: an `erasure.failed` `error` with the driver's
    text shows the step and the kind; any other subject is as stored."""
    import asyncio
    import json
    from datetime import UTC, datetime

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    text = "Code: 210. Connection refused (ch-internal-7:9440) ALTER TABLE loom.memory"
    failed = json.dumps({"erasure_id": "e1", "error": f"memory.tombstone: ValueError: {text}"})
    other = json.dumps({"key": "k", "note": text})
    now = datetime.now(UTC)

    class _CH:
        async def query_all(self, sql, params=None):
            if "loom.audit_log" not in sql:
                return []
            # Rows as the tail's read returns them (`audit_repo.list_page`).
            row = {"ts": now, "org": "o", "namespace": "n", "actor": "a", "request_id": "r"}
            return [
                {**row, "event_type": "erasure.failed", "subject": failed},
                {**row, "event_type": "memory.set", "subject": other},
            ]

        async def query_one(self, sql, params=None):
            return None

        async def insert(self, *a, **k):
            return None

    async def _no_types(org, namespace):
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = asyncio.run(
        ns_handlers.handle_namespace_snapshot(
            NamespaceSnapshotInput(org="o", namespace="n", include_audit_tail_n=5)
        )
    )
    tail = [json.loads(a.subject_json) for a in out.audit_tail]
    assert tail[0]["error"] == "memory.tombstone: ValueError"
    assert out.audit_tail[1].subject_json == other


def test_snapshot_audits_each_high_row_it_carries(monkeypatch) -> None:
    """A snapshot carries high rows on purpose, for a restore; each one is audited as a key
    read of a high row is."""
    import asyncio

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput
    from server.memory.app import snapshot_rows
    from server.observability import audit

    def row(key: str, sensitivity: str) -> dict:
        return {
            "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "run_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"v"',
            "confidence": 1.0,
            "source_trace": "",
            "pinned": 0,
            "sensitivity": sensitivity,
        }

    class _CH:
        async def query_all(self, sql, params=None):
            return []

        async def query_one(self, sql, params=None):
            return None

        async def insert(self, *a, **k):
            return None

    async def _rows(*_a, **_k):
        return snapshot_rows.NamespaceRows([row("plain", ""), row("vault", "high")])

    async def _no_types(org, namespace):
        return []

    audited: list[list[str]] = []

    async def _emit_many(event, **kw):
        audited.append([s["memory_key"] for s in kw["subjects"]])

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(snapshot_rows, "read_namespace", _rows)
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    monkeypatch.setattr(audit, "emit_many", _emit_many)
    out = asyncio.run(
        ns_handlers.handle_namespace_snapshot(NamespaceSnapshotInput(org="o", namespace="n"))
    )
    assert len(out.memories) == 2 and audited == [["vault"]]


def test_a_copys_source_is_kept_only_for_a_reader_of_it_and_a_blank_lineage_restores(
    monkeypatch,
) -> None:
    """A row copied from `notes`, which the caller reads, keeps its lineage; one copied
    from `vault`, which it does not, carries none, and the audit tail follows the same
    rule. Each source the caller reads is recorded as one the op named: `ledger`, which
    a lineage alone names, and `notes`, which the tail names too. Fails when the
    snapshot names `vault` or keeps the id of a memory there, drops a source the caller
    reads, checks a source twice, records a source under another transport, or when a
    row without lineage does not restore as an uncopied row."""
    import asyncio
    import json
    from datetime import UTC, datetime

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.auth import authz
    from server.identity.api.models import NamespaceSnapshotInput
    from server.identity.app import restricted_access
    from server.memory.app import snapshot_rows

    source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "source"))

    def row(key: str, source: str) -> dict:
        return {
            "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "run_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"v"',
            "confidence": 1.0,
            "source_trace": "",
            "pinned": 0,
            "sensitivity": "",
            "cross_promoted_from_namespace": source,
            "cross_promoted_from_memory_id": source_id if source else None,
        }

    def copied(source: str) -> dict:
        subject = {"from_namespace": source, "from_memory_id": source_id, "to_namespace": "n"}
        return {
            "ts": datetime.now(UTC),
            "event_type": "memory.cross_promote",
            "org": "o",
            "namespace": "n",
            "actor": "a",
            "subject": json.dumps(subject),
            "request_id": f"r-{source}",
        }

    class _CH:
        async def query_all(self, sql, params=None):
            return [copied("notes"), copied("vault")] if "loom.audit_log" in sql else []

        async def query_one(self, sql, params=None):
            return None

        async def insert(self, *a, **k):
            return None

    async def _rows(*_a, **_k):
        return snapshot_rows.NamespaceRows(
            [row("shared", "notes"), row("sealed", "vault"), row("kept", "ledger"), row("own", "")]
        )

    async def _no_types(org, namespace):
        return []

    asked: list[str] = []

    async def row_in_scope(org, namespace, *_a, **_k):
        asked.append(namespace)
        return namespace in ("notes", "ledger")

    noted: list[tuple[str, str]] = []

    async def note(_auth, *, namespace, transport, **_k):
        noted.append((namespace, transport))
        return False

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(snapshot_rows, "read_namespace", _rows)
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    out = asyncio.run(
        ns_handlers.handle_namespace_snapshot(NamespaceSnapshotInput(org="o", namespace="n"))
    )
    lineage = {
        m.memory_key: (m.cross_promoted_from_namespace, m.cross_promoted_from_memory_id)
        for m in out.memories
    }
    assert lineage == {
        "shared": ("notes", source_id),
        "sealed": ("", ""),
        "kept": ("ledger", source_id),
        "own": ("", ""),
    }
    tail = [json.loads(a.subject_json) for a in out.audit_tail]
    assert [(t["from_namespace"], t["from_memory_id"]) for t in tail] == [
        ("notes", source_id),
        ("", ""),
    ]
    assert sorted(asked) == ["ledger", "notes", "vault"]
    assert sorted(noted) == [("ledger", "op"), ("notes", "op")]
    # The withheld row restores as an uncopied one.
    sealed = next(m for m in out.memories if m.memory_key == "sealed")
    [restored] = snapshot_rows.checked_rows(
        snapshot_rows.restore_rows(
            [snapshot_rows.RestoredRow.as_sent(sealed)],
            org="o",
            target_namespace="t",
            rebind_agent=None,
            version_base=1,
            actor="h",
        )
    )
    assert restored["cross_promoted_from_namespace"] == ""
    assert not restored["cross_promoted_from_memory_id"]


def test_the_audit_tail_answers_a_runs_counts_by_the_callers_label_scope_of_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tail holds a copy rule run of `notes`, which the caller reads, and one of
    `vault`, which it does not. The first is kept whole only while the caller's label
    scope of `notes` leaves none of its memories out, and the second never. Fails when the
    snapshot stops passing the sources whose counts the caller is served to the
    projection, or passes one its label scope leaves memories out of."""
    import asyncio
    import json
    from datetime import UTC, datetime

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.auth import authz
    from server.core import label_scope
    from server.identity.api.models import NamespaceSnapshotInput
    from server.identity.app import restricted_access
    from server.memory.app import snapshot_rows
    from server.memory.domain.copy_rules import RUN_EVENT

    def ran(source: str) -> dict[str, Any]:
        subject = {"rule_id": "r", "from_namespace": source, "matched": 3, "applied": 1}
        return {
            "ts": datetime.now(UTC),
            "event_type": RUN_EVENT,
            "org": "o",
            "namespace": "n",
            "actor": "a",
            "subject": json.dumps(subject),
            "request_id": f"r-{source}",
        }

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [ran("notes"), ran("vault")] if "loom.audit_log" in sql else []

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _rows(*_a: Any, **_k: Any) -> snapshot_rows.NamespaceRows:
        return snapshot_rows.NamespaceRows([])

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    async def row_in_scope(org: str, namespace: str, *_a: Any, **_k: Any) -> bool:
        return namespace == "notes"

    async def note(_auth: Any, **_k: Any) -> bool:
        return False

    lapsed: list[bool] = []

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        unheld = {t: ("r9#0:default_label",) for t in targets if lapsed[-1]}
        return label_scope.LabelScope(targets=tuple(targets), unheld=unheld)

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(snapshot_rows, "read_namespace", _rows)
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    monkeypatch.setattr(label_scope, "_loader", loader)
    projected = {"rule_id": "r", "from_namespace": "", "applied": 1, "source_counts": "withheld"}
    for leaves_out in (False, True):
        lapsed.append(leaves_out)
        out = asyncio.run(
            ns_handlers.handle_namespace_snapshot(
                NamespaceSnapshotInput(org="o", namespace="n", include_audit_tail_n=5)
            )
        )
        tail = [json.loads(a.subject_json) for a in out.audit_tail]
        notes = projected if leaves_out else json.loads(ran("notes")["subject"])
        assert tail == [notes, projected], leaves_out


def _restore(
    monkeypatch,
    grants: list[dict],
    *,
    counts: Any = None,
    first: dict | None = None,
    snapshot_id: str = "",
) -> tuple[list[dict], list[dict], Any]:
    """A restore of a payload holding `grants` alone, whose memory rows count `counts` (a
    `RestoreCounts`), of snapshot `snapshot_id`: the grant rows it writes, the counts its
    audit row records, and its answer. `first`: the counts an earlier restore of the
    snapshot recorded, so this one is its replay."""
    import asyncio
    import json
    from contextlib import asynccontextmanager
    from datetime import datetime

    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    from server.identity.api.models import NamespaceRestoreInput, NamespaceSnapshotOutput
    from server.memory.app import snapshot_rows
    from server.observability import audit

    inserted: list[dict] = []
    recorded: list[dict] = []

    class _CH:
        async def query_one(self, sql, params=None):
            if first is None:
                return None  # no earlier restore of this snapshot
            return {"subject": json.dumps({"counts": first})}

    @asynccontextmanager
    async def held(*_a):
        yield

    async def nothing(*_a, **_k):
        return None

    async def no_memories(*_a, **_k):
        return ns_handlers._Restored([], [], 0, 0, counts or snapshot_rows.RestoreCounts())

    async def insert(rows, **_k):
        inserted.extend(rows)

    async def emit_strict(**kw):
        recorded.append(kw["subject"]["counts"])

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(ns_handlers, "account_change", held)
    monkeypatch.setattr(ns_handlers.namespaces_repo, "fetch_row", nothing)
    monkeypatch.setattr(ns_handlers, "_restore_payload", no_memories)
    monkeypatch.setattr(ns_handlers, "_write_target_row", nothing)
    monkeypatch.setattr(ns_handlers, "_restore_types", nothing)
    monkeypatch.setattr(ns_handlers.grants_repo, "insert_rows", insert)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    monkeypatch.setattr(registry, "refuse_taken_name", nothing)
    monkeypatch.setattr(registry, "insert_admin_grant", nothing)
    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    payload = NamespaceSnapshotOutput(
        snapshot_id=snapshot_id or str(uuid.uuid4()),
        org="o",
        source_namespace="n",
        created_at=datetime(2026, 1, 1),
        memory_count=0,
        type_count=0,
        grant_count=len(grants),
        audit_tail_count=0,
        include_embeddings=False,
        memories=[],
        types=[],
        grants=grants,
        audit_tail=[],
    )
    out = asyncio.run(
        ns_handlers.handle_namespace_restore(
            NamespaceRestoreInput(org="o", target_namespace="t", payload=payload)
        )
    )
    assert recorded == ([] if first is not None else [out.counts])
    return inserted, recorded, out


def test_a_restore_answers_records_and_replays_the_kind_rows_it_left_out(monkeypatch) -> None:
    """Fails when the count of the kinds' rows a restore left out because their label is
    stored apart (`skipped_kind_row_apart`) is missing from its answer, from the counts
    its audit row records, or from a replay of the snapshot, which answers those counts."""
    from server.memory.app import snapshot_rows

    sid = str(uuid.uuid4())
    left_out = snapshot_rows.RestoreCounts(skipped_kind_row_apart=2)
    _, recorded, out = _restore(monkeypatch, [], counts=left_out, snapshot_id=sid)
    assert out.restored and out.counts["skipped_kind_row_apart"] == 2
    assert recorded == [out.counts]
    _, again, replay = _restore(monkeypatch, [], first=recorded[0], snapshot_id=sid)
    assert not replay.restored and again == []
    assert replay.counts == out.counts


def test_a_restore_leaves_out_a_grant_to_public_or_to_an_operator(monkeypatch) -> None:
    """Fails when a snapshot an older build took restores a grant under `public`, a row a
    later build would read as the public principal, or a platform grant, which the org's
    admins give again themselves, or when the restore does not say it left each out."""
    grants = [
        {"subject": "Public", "role": "writer", "granted_by": "op"},
        {"subject": "x@example.com", "role": "viewer", "granted_by": "op"},
        {"subject": "platform:sa:operator", "role": "viewer", "granted_by": "op"},
    ]
    inserted, _, out = _restore(monkeypatch, grants)
    assert [(r["subject"], r["role"]) for r in inserted] == [("x@example.com", "viewer")]
    assert out.counts["grants_public_reserved"] == 1 and out.counts["grants"] == 3
    assert out.counts["grants_platform_dropped"] == 1
    assert "grants_expired" not in out.counts


def test_a_restore_keeps_each_grants_expiry_and_reason(monkeypatch) -> None:
    """A grant comes back ending when it did and saying why it was given; one past its
    expiry stays out, counted apart from a grant to `public`."""
    from datetime import UTC, datetime, timedelta

    ends = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    grants = [
        {
            "subject": "ann",
            "role": "viewer",
            "granted_by": "op",
            "expires_at": ends,
            "reason": "audit",
        },
        {"subject": "bo", "role": "writer", "granted_by": "op", "reason": "on call"},
        {
            "subject": "cy",
            "role": "viewer",
            "granted_by": "op",
            "expires_at": datetime.now(UTC) - timedelta(seconds=1),
        },
    ]
    inserted, _, out = _restore(monkeypatch, grants)
    assert [(r["subject"], r["expires_at"], r["reason"]) for r in inserted] == [
        ("ann", ends.replace(tzinfo=None), "audit"),
        ("bo", None, "on call"),
    ]
    assert out.counts["grants_expired"] == 1 and "grants_public_reserved" not in out.counts
