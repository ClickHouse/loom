"""`namespace.restore` writes a snapshot's grant classes as `grants.create` writes them: a
name that is no class name, or more than one grant lists, is refused by the model; a class
the deployment does not define is refused 422 `field_class_undefined`, and any class waits
for every live replica (503 `rollout_incomplete`), each before anything is written."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pydantic
import pytest

from server.auth import field_access
from server.core.errors import OverloadedError, ValidationError
from server.core.field_classes import MAX_GRANT_CLASSES
from server.identity.api.models import (
    NamespaceRestoreInput,
    NamespaceSnapshotOutput,
    _SnapshotGrantRow,
)
from server.identity.app import namespace, namespace_snapshot
from server.identity.store import namespaces as namespaces_store


def _payload(*grants: _SnapshotGrantRow) -> NamespaceSnapshotOutput:
    return NamespaceSnapshotOutput(
        snapshot_id="99999999-9999-9999-9999-999999999999",
        org="acme",
        source_namespace="support",
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
        memory_count=0,
        type_count=0,
        grant_count=len(grants),
        audit_tail_count=0,
        include_embeddings=False,
        memories=[],
        types=[],
        grants=list(grants),
        audit_tail=[],
    )


def _grant(*classes: str, subject: str = "jane@example.com") -> _SnapshotGrantRow:
    return _SnapshotGrantRow(
        subject=subject, role="viewer", granted_by="owner", field_classes=list(classes)
    )


@pytest.mark.parametrize(
    "classes",
    [["contact,customer_id"], ["Contact"], [f"c{i}" for i in range(MAX_GRANT_CLASSES + 1)]],
)
def test_a_name_that_is_no_class_name_or_too_many_are_refused_by_the_model(
    classes: list[str],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        _grant(*classes)


@pytest.fixture
def restore(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A restore into a new namespace whose writes are recorded, and whose rollout gate
    passes until a test closes it."""

    @asynccontextmanager
    async def lock(*_: Any) -> AsyncIterator[None]:
        yield

    writes = SimpleNamespace(payload=AsyncMock(return_value=([], 0, 0)), rolled_out=True)

    async def rollout() -> None:
        if not writes.rolled_out:
            raise OverloadedError("not yet", retry_after_s=30, reason="rollout_incomplete")

    ch = SimpleNamespace(query_one=AsyncMock(return_value=None))
    monkeypatch.setattr(namespace_snapshot, "account_change", lock)
    monkeypatch.setattr(namespace_snapshot, "get_client", lambda: ch)
    monkeypatch.setattr(namespace, "resolve_subject", lambda _org: "owner")
    monkeypatch.setattr(namespace, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(namespaces_store, "fetch_row", AsyncMock(return_value=None))
    monkeypatch.setattr(namespace_snapshot, "_restore_payload", writes.payload)
    monkeypatch.setattr(field_access, "require_rollout", rollout)
    return writes


async def _restore(*grants: _SnapshotGrantRow) -> Any:
    return await namespace_snapshot.handle_namespace_restore(
        NamespaceRestoreInput(org="acme", target_namespace="support2", payload=_payload(*grants))
    )


async def test_an_undefined_class_is_refused_before_anything_is_written(
    restore: SimpleNamespace,
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _restore(_grant(), _grant("contact", "retired_class", subject="ann@example.com"))
    assert refused.value.extra["reason"] == "field_class_undefined"
    assert refused.value.extra["field"] == "payload.grants"
    restore.payload.assert_not_awaited()


async def test_a_class_waits_for_every_live_replica_before_anything_is_written(
    restore: SimpleNamespace,
) -> None:
    restore.rolled_out = False
    with pytest.raises(OverloadedError) as refused:
        await _restore(_grant("contact"))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    restore.payload.assert_not_awaited()


async def test_grants_with_no_class_never_wait_for_the_fleet(restore: SimpleNamespace) -> None:
    """The gate stays closed and the public principal's row lists an undefined class: a
    restore whose other grants list none is past both checks once it reads its payload."""
    restore.rolled_out = False
    restore.payload.side_effect = RuntimeError("past the checks")
    with pytest.raises(RuntimeError, match="past the checks"):
        await _restore(_grant(), _grant("retired_class", subject="public"))
