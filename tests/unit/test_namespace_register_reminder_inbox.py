"""A namespace's reminder inbox on the registry row: `namespace.register` takes only a
task inbox the namespace itself owns, keeps the stored inbox when the call omits the
field and clears it on the empty name; `namespace.get` and `namespace.list` serve it; an
instance import lands the namespace with none."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.api.models import (
    NamespaceGetInput,
    NamespaceListInput,
    NamespaceRegisterInput,
)
from server.identity.app import namespace as h

NOW = datetime(2026, 9, 28, 12, 0, 0)
ORG, NS, OTHER = "acme", "support", "billing"
# The org's task inboxes, by name, with the namespace that owns each.
INBOXES = {"support-reviews": NS, "billing-reviews": OTHER}


class _Registry:
    """The registry row of `support` and what each register wrote over it."""

    def __init__(self, stored: dict[str, Any] | None) -> None:
        self.stored = stored
        self.written: list[dict[str, Any]] = []
        self.owner_reads: list[tuple[str, str]] = []
        self.owner_read_fails = False

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.namespaces", table
        self.written += rows
        self.stored = dict(rows[0])


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    world = _Registry(
        {
            "org": ORG,
            "namespace": NS,
            "owner_email": "owner@example.com",
            "kind": "memory",
            "tags": [],
            "conversation_logging_enabled": False,
            "classification": "standard",
            "created_at": NOW,
        }
    )

    @asynccontextmanager
    async def _held(org: str, namespace: str) -> Any:
        yield

    async def _fetch_row(org: str, namespace: str, *, ch: Any) -> dict[str, Any] | None:
        return dict(world.stored) if world.stored is not None else None

    async def _admin(*_: Any, **__: Any) -> None:
        return None

    async def _fetch_inbox_row(org: str, inbox: str) -> dict[str, Any] | None:
        world.owner_reads.append((org, inbox))
        if world.owner_read_fails:
            raise BackendUnavailableError("the inbox read failed")
        owner = INBOXES.get(inbox)
        return {"inbox": inbox, "owner_namespace": owner} if org == ORG and owner else None

    monkeypatch.setattr(h, "get_client", lambda: world)
    monkeypatch.setattr(h, "resolve_subject", lambda: "owner@example.com")
    monkeypatch.setattr(h, "account_change", _held)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", _fetch_row)
    monkeypatch.setattr(h, "require_admin_of_existing", _admin)
    monkeypatch.setattr(h.grant_cache, "changed", _admin)
    monkeypatch.setattr("server.tasks.store.repo.fetch_inbox_row", _fetch_inbox_row)
    return world


async def _register(**kw: Any) -> None:
    await h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="owner@example.com", **kw)
    )


async def test_an_inbox_another_namespace_owns_is_refused(registry: _Registry) -> None:
    """Fails when the register accepts any inbox name: the readers of another
    namespace's inbox would then read which of this namespace's accounts should act."""
    for foreign in ("billing-reviews", "no-such-inbox"):
        with pytest.raises(ValidationError) as refused:
            await _register(reminder_inbox=foreign)
        assert str(refused.value) == (
            "reminder_inbox must name an existing task inbox owned by this namespace"
        )
    assert registry.owner_reads == [(ORG, "billing-reviews"), (ORG, "no-such-inbox")]
    assert registry.written == []
    await _register(reminder_inbox="support-reviews")
    assert [row["reminder_inbox"] for row in registry.written] == ["support-reviews"]


async def test_an_inbox_whose_owner_cannot_be_read_is_refused(registry: _Registry) -> None:
    """Fails when a failed ownership read stores the inbox unchecked."""
    registry.owner_read_fails = True
    with pytest.raises(BackendUnavailableError):
        await _register(reminder_inbox="support-reviews")
    assert registry.written == []


async def test_an_omitted_field_keeps_the_stored_inbox(registry: _Registry) -> None:
    """Fails when a register without the field clears the inbox: a settings write from a
    client that does not know the field would turn the reminder off."""
    await _register(reminder_inbox="support-reviews")
    await _register(description="what support knows")
    assert [row["reminder_inbox"] for row in registry.written] == ["support-reviews"] * 2
    # The stored inbox is not read again for a call that does not name it.
    assert registry.owner_reads == [(ORG, "support-reviews")]
    # A fresh row holds none.
    fresh = h.registry_row(
        NamespaceRegisterInput(org=ORG, namespace="new", owner_email="o@x"), None, NOW
    )
    assert fresh["reminder_inbox"] == ""


async def test_an_empty_string_clears_it(registry: _Registry) -> None:
    await _register(reminder_inbox="support-reviews")
    await _register(reminder_inbox="")
    assert [row["reminder_inbox"] for row in registry.written] == ["support-reviews", ""]
    # The empty name is no inbox: nothing is read for it.
    assert registry.owner_reads == [(ORG, "support-reviews")]


async def test_a_collection_names_no_inbox(registry: _Registry) -> None:
    """`namespace.register` is the one op that writes the field, and it refuses a
    collection before it reads anything."""
    with pytest.raises(ValidationError, match="collection operations only"):
        await h.handle_namespace_register(
            NamespaceRegisterInput(
                org=ORG, namespace="col-a", owner_email="o@x", reminder_inbox="support-reviews"
            )
        )
    assert registry.owner_reads == [] and registry.written == []


class _Reads:
    """A client that answers both reads with one row and has no write to call."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.statements: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.statements.append(sql)
        return dict(self.row) if self.row is not None else None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append(sql)
        return [dict(self.row)] if self.row is not None else []


async def test_get_and_list_serve_the_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when either read leaves the column out of its statement or its answer."""

    async def _no_types(org: str, namespace: str) -> list[dict[str, Any]]:
        return []

    async def _no_guide(org: str, namespaces: list[str]) -> dict[str, Any]:
        return {}

    async def _every_collection(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", _no_types)
    monkeypatch.setattr(h.namespace_guides, "summaries", _no_guide)
    monkeypatch.setattr("server.auth.context.collection_clause", _every_collection)
    row = {
        "namespace": NS,
        "kind": "memory",
        "owner_email": "owner@example.com",
        "description": "",
        "tags": [],
        "active": 1,
        "conflict_threshold": None,
        "classification": "standard",
        "created_at": NOW,
        "updated_at": NOW,
    }
    for stored, served in (("support-reviews", "support-reviews"), ("", ""), (None, "")):
        reads = _Reads({**row, "reminder_inbox": stored})
        monkeypatch.setattr(h, "get_client", lambda reads=reads: reads)
        got = await h.handle_namespace_get(NamespaceGetInput(org=ORG, namespace=NS))
        listed = await h.handle_namespace_list(NamespaceListInput(org=ORG))
        assert (got.reminder_inbox, listed.rows[0].reminder_inbox) == (served, served)
        assert all("reminder_inbox" in sql for sql in reads.statements), reads.statements
    # A namespace that is not found serves no inbox, as it serves no budget inbox.
    monkeypatch.setattr(h, "get_client", lambda: _Reads(None))
    missing = await h.handle_namespace_get(NamespaceGetInput(org=ORG, namespace=NS))
    assert (missing.found, missing.reminder_inbox, missing.budget_alert_inbox) == (
        False,
        None,
        None,
    )


def test_an_import_clears_the_inbox() -> None:
    """Fails when an imported namespace keeps the source's inbox: the name means nothing
    in the target, or names an inbox another namespace owns there. The landed row is
    compared whole in `tests/unit/test_instance_consolidation.py`."""
    from server.cli import instance_import as imp

    source = {"namespace": NS, "reminder_inbox": "support-reviews", "budget_alert_inbox": "ops"}
    landed = {**source, **imp._CLEARED}
    assert (landed["reminder_inbox"], landed["budget_alert_inbox"]) == ("", "")
