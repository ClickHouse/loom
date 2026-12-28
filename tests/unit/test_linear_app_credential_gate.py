"""The fleet gate of a tracker source's app client credentials: an add or a rotation that
would store them waits until every live process reads them, since an older build would
send the JSON object to the tracker as an API key; an API key and a dry run wait for
nothing.

A defect these fail on: the gate read from `gate_of`, which an add with project items alone
never opens, a rotation that stores the credential before the fleet reads it, and an API
key held up by the gate."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.core.secrets_at_rest import unseal
from server.knowledge.api.models_sources import KnowledgeSourceRotateInput
from server.knowledge.app import source_gates
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import LINEAR_APP_CREDENTIAL_MIGRATION, LINEAR_ISSUES_MIGRATION
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)
PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
KEY = "lin_api_unit-test-key"
APP = '{"client_id": "app-client-id", "client_secret": "app-client-secret"}'


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The fleet reads a call makes; every live process runs `at` and the ones below it."""
    state: dict[str, Any] = {"at": LINEAR_APP_CREDENTIAL_MIGRATION - 1, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _tracker(**kw: Any) -> Any:
    body = {"name": "tracker", "kind": "linear", "config": {"project_ids": [PROJECT]}}
    return _add(**(body | kw))


def _rotate(credential: str) -> KnowledgeSourceRotateInput:
    return KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="tracker", credential=credential)


def _refused(call: Any) -> tuple[Any, ...]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    detail = e.value.to_detail()
    return (detail["code"], detail["reason"], detail["retry_after_s"])


def _stored(fake: _Store) -> str:
    return unseal("knowledge_sources.credential", fake.rows[(ORG, NS, "tracker")].credential_enc)


def test_the_gate_reads_the_credential_s_form() -> None:
    assert source_gates.credential_gate("linear", APP) == LINEAR_APP_CREDENTIAL_MIGRATION
    assert source_gates.credential_gate("linear", f"\n{APP}\n") == LINEAR_APP_CREDENTIAL_MIGRATION
    assert source_gates.credential_gate("linear", KEY) == 0
    assert source_gates.credential_gate("notion", APP) == 0


def test_the_gate_migration_is_a_comment_only_file() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [found] = migrations.glob(f"{LINEAR_APP_CREDENTIAL_MIGRATION:03d}_*.sql")
    assert found.name == f"{LINEAR_APP_CREDENTIAL_MIGRATION}_linear_app_credential_gate.sql"
    lines = [ln for ln in found.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)
    assert LINEAR_APP_CREDENTIAL_MIGRATION > LINEAR_ISSUES_MIGRATION


def test_an_add_with_app_credentials_waits_for_the_fleet(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    assert _refused(app.handle_knowledge_source_add(_tracker(credential=APP))) == ROLLOUT
    assert fake.rows == {} and fake.probes == []
    assert fleet["asked"] == [LINEAR_APP_CREDENTIAL_MIGRATION]
    fleet["at"] = LINEAR_APP_CREDENTIAL_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_tracker(credential=APP)))
    assert _stored(fake) == APP
    assert "app-client-secret" not in fake.rows[(ORG, NS, "tracker")].credential_enc


def test_a_dry_run_with_app_credentials_waits_for_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_tracker(credential=APP, dry_run=True)))
    assert out.dry_run and fake.rows == {} and len(fake.probes) == 1
    assert fleet["asked"] == []


def test_an_api_key_waits_for_nothing(fake: _Store, fleet: dict[str, Any]) -> None:
    asyncio.run(app.handle_knowledge_source_add(_tracker(credential=KEY)))
    asyncio.run(app.handle_knowledge_source_rotate(_rotate(KEY + "-new")))
    assert _stored(fake) == KEY + "-new" and fleet["asked"] == []


def test_a_rotation_to_app_credentials_waits_for_the_fleet(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_tracker(credential=KEY)))
    before, probes = fake.rows[(ORG, NS, "tracker")], len(fake.probes)
    assert _refused(app.handle_knowledge_source_rotate(_rotate(APP))) == ROLLOUT
    assert fake.rows[(ORG, NS, "tracker")] == before and len(fake.probes) == probes
    fleet["at"] = LINEAR_APP_CREDENTIAL_MIGRATION
    asyncio.run(app.handle_knowledge_source_rotate(_rotate(APP)))
    assert _stored(fake) == APP and fake.probes[-1][2] == APP
