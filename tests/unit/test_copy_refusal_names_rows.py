"""A namespace restore or rollback refused for the text of its rows names them: the 422
of a blacklist pattern and the 422 of a previous deletion each list the refused rows by
key and agent, the first 50, and count them all. No value and no second pattern is
served, a single write's refusal keeps its fields, and no memory row is written."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.core import pg, pg_registry
from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRestoreInput, NamespaceSnapshotOutput
from server.identity.app import namespace_snapshot as namespaces
from server.memory import store
from server.memory.app import blacklist_guard, namespace_rollback, snapshot_rows
from server.memory.domain.rollback import RollbackAction, RollbackPlan
from server.memory.store import pg_memory, refusals
from server.observability import audit
from server.settings import settings
from tests.unit.test_blacklist_restore_paths import guarded as guarded  # the fixture
from tests.unit.test_blacklist_restore_paths import row
from tests.unit.test_memory_refusals import _Policy

# The `guarded` pattern is the substring "blocked" in namespace `n` of org `o`.
BLOCKED = "the blocked secret"
# What the target's writers deleted, and a text that holds it.
DELETED, HOLDS_DELETED = "copper lark", "A copper lark sings at dawn"
NOW = datetime.now(UTC).replace(tzinfo=None)


def keyed(key: str, value: str, agent: str = "a") -> store.MemoryRow:
    return row(value).model_copy(update={"memory_key": key, "agent": agent})


def version_rows(*pairs: tuple[str, str]) -> list[dict[str, Any]]:
    return [store.build_memory_version_row(keyed(key, value)) for key, value in pairs]


def named(*keys: str, agent: str = "a") -> list[dict[str, str]]:
    return [{"memory_key": key, "agent": agent} for key in keys]


@asynccontextmanager
async def _held(*_a: Any) -> AsyncIterator[None]:
    yield


def _snapshot(*pairs: tuple[str, str]) -> NamespaceRestoreInput:
    payload = NamespaceSnapshotOutput(
        snapshot_id="22222222-2222-2222-2222-222222222222",
        org="o",
        source_namespace="source",
        created_at=datetime.now(UTC),
        memory_count=len(pairs),
        type_count=0,
        grant_count=0,
        audit_tail_count=0,
        include_embeddings=False,
        memories=[namespaces.snapshot_memory_row(r) for r in version_rows(*pairs)],
        types=[],
        grants=[],
        audit_tail=[],
    )
    return NamespaceRestoreInput(org="o", target_namespace="n", payload=payload)


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch, guarded: Any) -> _Policy:
    """The refusal ledger of a target whose writers deleted DELETED, as the authority in
    force reads it: the ClickHouse client, or the connection of a Postgres transaction
    whose locks are not taken."""
    ledger = _Policy(DELETED)

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_Policy]:
        yield ledger

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "lock_postgres", AsyncMock())
    return ledger


async def test_a_restore_names_every_row_a_pattern_refuses(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when the 422 of a restore names no row: it carries the pattern of the first
    refused value alone, and the caller cannot tell which rows of the payload to take
    out. Nothing of the namespace is written."""
    ch = SimpleNamespace(query_one=AsyncMock(return_value=None), insert=AsyncMock())
    grant = AsyncMock()
    monkeypatch.setattr(namespaces, "account_change", _held)
    monkeypatch.setattr(namespaces, "get_client", lambda: ch)
    monkeypatch.setattr(namespaces._registry, "resolve_subject", lambda: "owner")
    monkeypatch.setattr(namespaces._registry, "insert_admin_grant", grant)
    monkeypatch.setattr(
        namespaces._registry.registration, "refused_as_in_use", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(pg_registry, "row", AsyncMock(return_value=None))  # no such namespace
    monkeypatch.setattr(pg_memory, "erased_ids", AsyncMock(return_value=set()))
    restore = _snapshot(("k1", "fine"), ("k2", BLOCKED), ("k3", "fine"), ("k4", BLOCKED))
    with pytest.raises(HTTPException) as error:
        await namespaces.handle_namespace_restore(restore)
    detail = error.value.detail
    assert error.value.status_code == 422 and detail["code"] == "BLACKLISTED"
    assert detail["refused_rows"] == named("k2", "k4")
    assert detail["refused_rows_total"] == 2
    # The pattern, scope and reason are the first row's, as a single write names them.
    assert detail["pattern_id"] == "p" and detail["scope"] == "namespace"
    assert detail["message"] == (
        "'k2' (agent 'a'): value matches blacklist pattern 'p' "
        "(scope=namespace, reason=''); 1 more row is refused"
    )
    assert "secret" not in json.dumps(detail)
    ch.insert.assert_not_awaited()
    grant.assert_not_awaited()


async def test_a_refusal_lists_fifty_rows_and_counts_them_all(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a payload of many refused rows answers with one of them, or with a
    list as long as the payload: the detail holds the first 50 in payload order and the
    count of all."""
    written = AsyncMock()
    monkeypatch.setattr(store, "insert_memory_versions", written)
    rows = version_rows(("kept", "fine"), *((f"k{i}", BLOCKED) for i in range(53)))
    with pytest.raises(HTTPException) as error:
        await snapshot_rows.insert_version_rows(rows, ch=object())
    detail = error.value.detail
    assert detail["refused_rows"] == named(*(f"k{i}" for i in range(50)))
    assert detail["refused_rows_total"] == 53
    assert detail["message"].endswith("; 52 more rows are refused")
    written.assert_not_awaited()


async def test_a_check_the_work_budget_cuts_short_names_no_row(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a check that a value too long to check ends answers for the rows
    before it: no row past it was checked, so a pattern, a list and a count would not be
    of the whole payload. The refusal is that value's, as a single write gets it."""
    over = blacklist_guard._over_budget("o", "n", "namespace", 9, 9, alone=False)
    found = iter([blacklist_guard._entry("o").patterns[0], over])
    monkeypatch.setattr(
        blacklist_guard, "find_match", AsyncMock(side_effect=lambda **_: next(found))
    )
    rows = version_rows(("k1", BLOCKED), ("k2", "long"), ("k3", BLOCKED))
    with pytest.raises(HTTPException) as error:
        await snapshot_rows.insert_version_rows(rows, ch=object())
    detail = error.value.detail
    assert detail["pattern_id"] == "" and "too long to check" in detail["message"]
    assert "refused_rows" not in detail and "refused_rows_total" not in detail


async def test_a_copy_of_one_value_keeps_the_single_write_refusal(guarded: Any) -> None:
    """An undo and a merge's summary check one value under no key: their 422 is a
    single write's, with no row list."""
    with pytest.raises(HTTPException) as error:
        await blacklist_guard.enforce_rows([{"org": "o", "namespace": "n", "value": BLOCKED}])
    assert error.value.detail == {
        "code": "BLACKLISTED",
        "message": "value matches blacklist pattern 'p' (scope=namespace, reason='')",
        "scope": "namespace",
        "pattern_id": "p",
        "reason": "",
    }


def _plan(*keys: str) -> RollbackPlan:
    return RollbackPlan(
        reinstate=[
            RollbackAction(
                agent="a",
                user_id="-",
                session_id="-",
                memory_key=key,
                action="reinstate",
                version_from=2,
                version_to=1,
            )
            for key in keys
        ],
        remove=[],
    )


def _rollback_of(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> AsyncMock:
    """A rollback whose plan reinstates `values` by key, a slice of two keys at a time;
    returns its apply pass, which a refused rollback must not reach."""

    async def reinstated(org: str, namespace: str, actions: Any, **_: Any) -> list[Any]:
        return [
            (keyed(a.memory_key, values[a.memory_key]), keyed(a.memory_key, "head"))
            for a in actions
        ]

    batches = AsyncMock()
    monkeypatch.setattr(namespace_rollback, "_INSERT_BATCH", 2)
    monkeypatch.setattr(namespace_rollback, "_reinstated", reinstated)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(namespace_rollback.protection_gate, "rejudged", batches)
    return batches


async def test_a_rollback_names_the_rows_a_pattern_refuses_in_every_slice(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a rollback stops at the first refused value of its first slice and
    names no row: the rows of the later slices are refused too, and the administrator
    learns of them one rollback at a time."""
    values = {"k0": "fine", "k1": BLOCKED, "k2": BLOCKED, "k3": "fine", "k4": BLOCKED}
    batches = _rollback_of(monkeypatch, values)
    with pytest.raises(HTTPException) as error:
        await namespace_rollback.apply_rollback(
            "o",
            "n",
            _plan(*values),
            applied_at=NOW,
            ch=object(),
            applied=namespace_rollback.Applied(),
        )
    detail = error.value.detail
    assert detail["code"] == "BLACKLISTED" and detail["pattern_id"] == "p"
    assert detail["refused_rows"] == named("k1", "k2", "k4")
    assert detail["refused_rows_total"] == 3
    assert "secret" not in json.dumps(detail)
    batches.assert_not_awaited()


@pytest.mark.deleted_value_check
async def test_a_rollback_names_the_rows_a_previous_deletion_refuses(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy
) -> None:
    """Fails when a rollback that would reinstate a deleted text is refused only by the
    write of the batch that holds it: that refusal names no row, and the batches before
    it are already written."""
    values = {"k0": "fine", "k1": "fine", "k2": HOLDS_DELETED, "k3": "fine", "k4": DELETED}
    batches = _rollback_of(monkeypatch, values)
    with pytest.raises(ValidationError) as error:
        await namespace_rollback.apply_rollback(
            "o",
            "n",
            _plan(*values),
            applied_at=NOW,
            ch=deleted,
            applied=namespace_rollback.Applied(),
        )
    detail = error.value.to_detail()
    assert detail == {
        "code": "VALIDATION_FAILED",
        "message": (
            "'k2' (agent 'a'): the value is refused by a previous deletion; 1 more row is refused"
        ),
        "reason": "forgotten",
        "refused_rows": named("k2", "k4"),
        "refused_rows_total": 2,
    }
    batches.assert_not_awaited()


@pytest.mark.deleted_value_check
async def test_a_restore_names_the_rows_a_previous_deletion_refuses(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy
) -> None:
    """Fails when a restore whose payload holds a deleted text is refused only by the
    write of the batch that holds it: that refusal names no row, and the batches before
    it are already written. The rows are read a batch at a time."""
    rows = version_rows(
        ("k1", "fine"), ("k2", HOLDS_DELETED), ("k3", "fine"), ("k4", "fine"), ("k5", DELETED)
    )
    deleted.query_one = AsyncMock(return_value=None)  # no earlier restore of this snapshot
    written = AsyncMock(return_value=(False, 0))
    monkeypatch.setattr(settings, "ch_restore_batch_rows", 2)
    monkeypatch.setattr(settings, "pg_restore_batch_rows", 2)
    monkeypatch.setattr(namespaces, "account_change", _held)
    monkeypatch.setattr(namespaces, "get_client", lambda: deleted)
    monkeypatch.setattr(namespaces.namespaces_repo, "fetch_row", AsyncMock(return_value=None))
    monkeypatch.setattr(namespaces._registry, "resolve_subject", lambda: "owner")
    monkeypatch.setattr(namespaces._registry, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(namespaces._registry, "insert_admin_grant", AsyncMock())
    monkeypatch.setattr(namespaces, "_restore_payload", AsyncMock(return_value=(rows, 0, 0)))
    monkeypatch.setattr(namespaces, "_write_target_row", AsyncMock())
    monkeypatch.setattr(namespaces.memory_snapshot, "insert_version_rows", written)
    monkeypatch.setattr(namespaces, "_restore_types", AsyncMock())
    monkeypatch.setattr(audit, "emit_strict", AsyncMock())
    with pytest.raises(ValidationError) as error:
        await namespaces.handle_namespace_restore(_snapshot(("k1", "fine")))
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED" and detail["reason"] == "forgotten"
    assert detail["refused_rows"] == named("k2", "k5")
    assert detail["refused_rows_total"] == 2
    assert "lark" not in json.dumps(detail)
    written.assert_not_awaited()
