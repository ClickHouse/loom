"""knowledge.source.list and knowledge.source.inspect on a source worker's registration:
how it reads is shown to every reader of the namespace, and the worker, profile and
account it runs on only to its owner and a namespace administrator."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.auth import authz
from server.core import request_work
from server.core.errors import AuthInsufficientError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceWorker,
)
from server.knowledge.app import connected_accounts
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig, encode_worker_source
from server.knowledge.domain.sources import KnowledgeSource
from server.operations.base import Role
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
OWNER = "owner@example.com"
WORKER_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
CONNECTION = UUID("0c0c0c0c-1111-4222-8333-444444444444")
DIGEST = "ab" * 32
# Past 2**53, so a JSON number would round it.
GENERATION = 2**60 + 1


def _registration(**changes: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "version": 1,
        "worker_id": WORKER_ID,
        "profile_digest": DIGEST,
        "approval_generation": 7,
        "owner_connection_id": CONNECTION,
        "owner_connection_generation": GENERATION,
        "selection_generation": 2,
        "mode": "selected_refresh",
        "reader_policy": "current_team_access",
        "interval_seconds": 900,
    }
    return encode_worker_source(
        org=ORG,
        namespace=NS,
        name="wiki",
        source_id=UUID("11111111-2222-4333-8444-555555555555"),
        owner=OWNER,
        config=WorkerSourceConfig(**{**fields, **changes}),
        selection=(
            ResourceIdentity(type="resource", id="urn:page:1"),
            ResourceIdentity(type="resource", id="urn:page:2"),
        ),
    )


def _assigned() -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest=DIGEST,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
    )
    return encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="notes",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:fleet:scout",
        registrant="sa:host-control",
        config=config,
        items=(AssignedItem(id="page-1"),),
    )


class _Store:
    def __init__(self, rows: list[KnowledgeSource]) -> None:
        self.rows = {row.name: row for row in rows}

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        return sorted(self.rows.values(), key=lambda row: row.name)

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return self.rows.get(name)

    async def read_states(self, org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def directory_row(self, org: str, namespace: str) -> Any:
        from server.knowledge.store.sources import DirectoryRow

        return DirectoryRow(inactive=False, claimed_at_signup=False)

    async def source_documents(self, org: str, namespace: str, tag: str) -> list[dict[str, Any]]:
        return []


_PUBLIC = KnowledgeSourceWorker(
    mode="selected_refresh", interval_seconds=900, team_access=True, resource_count=2
)
_FULL = _PUBLIC.model_copy(
    update={
        "worker_id": WORKER_ID,
        "profile_digest": DIGEST,
        "connection_id": CONNECTION,
        "connection_generation": str(GENERATION),
    }
)


def _seen(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[KnowledgeSource],
    *,
    admin: bool,
    caller: str | None,
) -> list[tuple[Any, Any]]:
    """(listed, inspected) entries of each row for a caller who holds the namespace's
    admin role or not, and whose canonical subject is `caller` (None: unverifiable)."""
    monkeypatch.setattr(source_ops, "store", _Store(rows))

    async def role(_org: str, _namespace: str, wanted: Role = Role.VIEWER, **_: Any) -> bool:
        return admin or wanted != Role.ADMIN

    own = (
        AsyncMock(side_effect=AuthInsufficientError("no personal identity"))
        if caller is None
        else AsyncMock(return_value=(ORG, caller))
    )
    monkeypatch.setattr(authz, "row_in_scope", role)
    monkeypatch.setattr(request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(connected_accounts, "own_subject", own)

    async def read() -> list[tuple[Any, Any]]:
        with acting_as(principal("viewer", subject=caller or "anon", namespaces=(NS,))):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
            return [
                (
                    entry,
                    await source_ops.handle_knowledge_source_inspect(
                        KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=entry.name)
                    ),
                )
                for entry in listed.sources
            ]

    return asyncio.run(read())


@pytest.mark.parametrize(
    ("admin", "caller", "expected"),
    [
        (False, OWNER, _FULL),
        (True, "admin@example.com", _FULL),
        (False, "reader@example.com", _PUBLIC),
        (False, None, _PUBLIC),
    ],
    ids=["owner", "namespace-admin", "other-reader", "unverifiable-caller"],
)
def test_a_registration_shows_its_binding_only_to_its_owner_and_an_admin(
    monkeypatch: pytest.MonkeyPatch, admin: bool, caller: str | None, expected: Any
) -> None:
    [(listed, inspected)] = _seen(monkeypatch, [_registration()], admin=admin, caller=caller)
    for shown in (listed, inspected):
        assert shown.worker == expected
        # The registration still shows no upstream identifier, credential or owner.
        assert shown.items == [] and shown.config == {} and shown.owner_subject == ""
    dumped = listed.model_dump_json()
    assert "urn:page" not in dumped and "approval" not in dumped


async def _public(row: KnowledgeSource) -> KnowledgeSourceWorker | None:
    # With no request bag, the operator check refuses: what every reader is shown.
    return await source_ops._worker_registration(row)


def test_a_live_owner_only_registration_has_no_interval() -> None:
    row = _registration(mode="live", reader_policy="owner_only", interval_seconds=None)
    worker = asyncio.run(_public(row))
    assert worker == KnowledgeSourceWorker(
        mode="live", interval_seconds=None, team_access=False, resource_count=2
    )


def test_any_other_source_has_no_worker_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    native = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="decks",
        kind="gdrive",
        source_id="33333333-2222-4333-8444-555555555555",
        items=[{"type": "folder", "id": "f1"}],
    )
    assigned = _assigned()
    seen = _seen(monkeypatch, [native, assigned], admin=True, caller=OWNER)
    by_name = {listed.name: (listed, inspected) for listed, inspected in seen}
    for listed, inspected in seen:
        assert listed.worker is None and inspected.worker is None
    # An assigned source keeps what it showed before.
    for shown in by_name["notes"]:
        assert shown.items == [{"id": "page-1"}]
        assert (shown.worker_subject, shown.reader, shown.managed_by) == (
            "sa:fleet:scout",
            "pages",
            "sa:host-control",
        )
