"""`namespace.register` with `label_person_writes`: an admin's call stores the setting
beside the namespace's other label settings and echoes it; a dry run echoes it and stores
nothing; the owner completing a registration, who is no admin, may not change it; MCP
refuses the field, which a person sets."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core.errors import AuthInsufficientError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as register
from server.identity.app import namespace_lifecycle
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.operations.registry import OPERATIONS_BY_NAME

OWNER = "owner@example.com"


class _CH:
    def __init__(self, stored: dict[str, Any]) -> None:
        self.stored = stored
        self.inserts: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        return dict(self.stored) if "FROM loom.namespaces" in sql else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.extend((table, dict(r)) for r in rows)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A namespace a first write registered with the caller as its owner; `admin` says
    whether the caller administers it, `put` holds each label settings write."""
    ch = _CH(
        {
            "owner_email": OWNER,
            "tags": [AUTO_REGISTER_TAG],
            "description": "plans",
            "visibility": "private",
            "active": True,
            "conversation_logging_enabled": False,
            "created_at": datetime(2026, 1, 1),
            "updated_at": datetime(2026, 1, 2),
        }
    )
    state: dict[str, Any] = {"admin": True, "put": [], "ch": ch}

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return bool(state["admin"])

    async def put_settings(org: str, namespace: str, *, set_by: str = "", **changes: Any) -> None:
        state["put"].append((org, namespace, changes))

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration == namespace_lifecycle.LIFECYCLE_MIGRATION

    monkeypatch.setattr(register, "get_client", lambda: ch)
    monkeypatch.setattr(register, "resolve_subject", lambda *_a, **_k: OWNER)
    monkeypatch.setattr(register, "_is_admin", is_admin)
    monkeypatch.setattr(namespace_labels, "put_settings", put_settings)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return state


def _register(**fields: Any) -> NamespaceRegisterInput:
    return NamespaceRegisterInput(
        org="o", namespace="team", owner_email=OWNER, tags=[AUTO_REGISTER_TAG], **fields
    )


async def test_an_admin_turns_it_on_and_the_answer_says_so(stored: Any) -> None:
    out = await register.handle_namespace_register(_register(label_person_writes=True))
    assert out.label_person_writes is True
    assert stored["put"] == [("o", "team", {"label_person_writes": True})]
    assert await register.handle_namespace_register(_register(description="x"))
    assert len(stored["put"]) == 1  # a call that omits it leaves it


async def test_a_dry_run_stores_nothing(stored: Any) -> None:
    out = await register.handle_namespace_register(
        _register(label_person_writes=False, dry_run=True)
    )
    assert out.label_person_writes is False and not out.registered
    assert stored["put"] == [] and stored["ch"].inserts == []


async def test_the_owner_completing_the_registration_may_not_change_it(stored: Any) -> None:
    stored["admin"] = False
    with pytest.raises(AuthInsufficientError):
        await register.handle_namespace_register(_register(label_person_writes=True))
    assert stored["put"] == [] and stored["ch"].inserts == []
    assert (await register.handle_namespace_register(_register(description="x"))).registered


def test_mcp_refuses_the_field() -> None:
    op = OPERATIONS_BY_NAME["namespace.register"]
    assert op.person_fields is not None
    named = op.person_fields(_register(label_person_writes=False))
    assert named == ("label_person_writes",)
    assert op.person_fields(_register()) == ()
