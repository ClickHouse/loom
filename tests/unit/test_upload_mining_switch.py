"""A namespace's `mine_uploads` switch: the migrations that add its column, its write by
`namespace.register` and `collection.settings_set` only once every live process runs the
first of them, its refusal to an owner completing a registration without admin, and the
worker's read of it, which an inactive namespace reads as off."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, machines
from server.core.errors import AuthInsufficientError, OverloadedError
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import collection_settings, upload_mining
from server.identity.app import namespace as h
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.domain.mining import MINE_UPLOADS_MIGRATION
from tests.unit.test_namespace_register_preserve import _existing
from tests.unit.test_namespace_user_corrections import _Fleet, _register

COLLECTION = "col-meetings"


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    seen = _Fleet()
    monkeypatch.setattr(machines, "fleet_at", seen.fleet_at)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "o@x")
    return seen


def _refused_for_the_rollout(refused: pytest.ExceptionInfo[OverloadedError]) -> bool:
    return refused.value.status_code == 503 and refused.value.extra == {
        "retry_after_s": 30,
        "reason": "rollout_incomplete",
    }


def test_the_gate_names_the_migrations_that_add_the_column() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    (path,) = MIGRATIONS_DIR.glob(f"{MINE_UPLOADS_MIGRATION:03d}_*.sql")
    assert path.name.endswith("_namespace_mine_uploads.sql")
    assert "ADD COLUMN IF NOT EXISTS `mine_uploads` Bool DEFAULT false" in path.read_text()
    (head,) = PG_MIGRATIONS_DIR.glob("*_namespace_mine_uploads.sql")
    assert "ADD COLUMN IF NOT EXISTS mine_uploads boolean NOT NULL DEFAULT false" in (
        " ".join(head.read_text().split())
    )


async def test_register_writes_the_switch_only_once_the_fleet_runs_its_migration(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet
) -> None:
    """Fails when an admin's switch is written before every live process runs the
    migration, whose older builds' rewrite resets it, or when a call that sends no switch
    reads the fleet or drops the stored one."""

    async def admin(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(h, "_is_admin", admin)
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], mine_uploads=False)
    with pytest.raises(OverloadedError) as refused:
        await _register(monkeypatch, stored, mine_uploads=True)
    assert _refused_for_the_rollout(refused) and fleet.asked == [MINE_UPLOADS_MIGRATION]
    fleet.ready = True
    [(_, [row])] = (await _register(monkeypatch, stored, mine_uploads=True)).inserts
    assert row["mine_uploads"] is True
    fleet.asked.clear()
    fleet.ready = False
    on = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], mine_uploads=True)
    [(_, [kept])] = (await _register(monkeypatch, on, description="notes")).inserts
    assert kept["mine_uploads"] is True and fleet.asked == []


async def test_an_owner_completing_a_registration_may_not_set_the_switch(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet
) -> None:
    """Fails when the auto-registered owner, who holds no admin, turns upload mining on
    while completing the registration, which spends the deployment's mining budget."""

    async def no_grant(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    fleet.ready = True
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], mine_uploads=False)
    with pytest.raises(AuthInsufficientError, match="not an admin"):
        await _register(monkeypatch, stored, mine_uploads=True)
    assert fleet.asked == []
    # The same owner completes a registration that sends no switch.
    [(_, [row])] = (await _register(monkeypatch, stored, description="notes")).inserts
    assert row["mine_uploads"] is False


class _Past(Exception):
    """The call reached the collection's lock: every check before its read passed."""


class _Lock:
    """The collection's lock, which ends the call as it is taken."""

    def __init__(self, *_a: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        raise _Past

    async def __aexit__(self, *_a: Any) -> None:
        pass


@pytest.fixture
def settings_set(monkeypatch: pytest.MonkeyPatch, fleet: _Fleet) -> _Fleet:
    """`collection.settings_set` up to the lock it takes before reading the collection."""
    monkeypatch.setattr(collection_settings, "get_client", lambda: object())
    monkeypatch.setattr(collection_settings, "account_change", _Lock)
    return fleet


async def test_collection_settings_write_the_switch_only_once_the_fleet_runs_its_migration(
    settings_set: _Fleet,
) -> None:
    """Fails when the switch is written before every live process runs the migration, or
    when a call that sends no switch reads the fleet for it."""
    sent = CollectionSettingsSetInput(org="o", namespace=COLLECTION, mine_uploads=True)
    with pytest.raises(OverloadedError) as refused:
        await collection_settings.handle_collection_settings_set(sent)
    assert _refused_for_the_rollout(refused) and settings_set.asked == [MINE_UPLOADS_MIGRATION]
    settings_set.ready = True
    with pytest.raises(_Past):
        await collection_settings.handle_collection_settings_set(sent)
    settings_set.asked.clear()
    other = CollectionSettingsSetInput(org="o", namespace=COLLECTION, recall_per_item="people")
    with pytest.raises(_Past):
        await collection_settings.handle_collection_settings_set(other)
    assert settings_set.asked == []


@pytest.mark.parametrize(
    ("row", "mined"),
    [
        ({"active": True, "mine_uploads": True}, True),
        ({"active": False, "mine_uploads": True}, False),
        ({"active": True, "mine_uploads": False}, False),
        ({"active": True}, False),
        (None, False),
    ],
)
async def test_the_worker_mines_the_uploads_of_an_active_namespace_with_the_switch_on(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, mined: bool
) -> None:
    """Fails when a deactivated namespace, one whose switch is off or unset, or one with no
    registry row reads as mining its uploads."""

    async def columns(org: str, namespaces: Any, names: Any, **_: Any) -> dict[str, Any]:
        assert (org, list(namespaces)) == ("acme", ["docs"])
        assert set(names) == {"namespace", "active", upload_mining.FIELD}
        return {} if row is None else {"docs": {"namespace": "docs", **row}}

    monkeypatch.setattr(namespaces_repo, "directory_columns", columns)
    assert await upload_mining.mines("acme", "docs") is mined
