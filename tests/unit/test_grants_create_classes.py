"""`grants.create`'s field classes: refused unless the deployment defines them, written
once every live replica reads them, kept across a write that does not name them, and
answered as the grant now lists them."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import field_access
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models_grants import GrantsCreateInput
from server.identity.app import grants as grants_mod
from server.identity.domain.grants import GrantState
from server.identity.store import grants as grants_repo

pytestmark = pytest.mark.usefixtures("no_directory_ties", "off_code_repos")


class _World:
    def __init__(self) -> None:
        self.existing: GrantState | None = None
        self.inserted: list[dict[str, Any]] = []
        # Each ask of the fleet, True for one answered from the process's cache.
        self.asks: list[bool] = []
        self.fleet_ready = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def find(org: str, ns: str, sub: str, **_: Any) -> GrantState | None:
        return w.existing

    async def insert(row: dict[str, Any], **_: Any) -> None:
        w.inserted.append(row)

    async def no_ceiling(*_a: Any, **_k: Any) -> None:
        return None

    async def require_rollout(*, cached: bool = False) -> None:
        w.asks.append(cached)
        if not w.fleet_ready:
            raise OverloadedError("not yet", retry_after_s=30, reason="rollout_incomplete")

    monkeypatch.setattr(grants_repo, "find_active_grant", find)
    monkeypatch.setattr(grants_repo, "find_any_grant", find)
    monkeypatch.setattr(grants_repo, "insert_row", insert)
    monkeypatch.setattr(grants_mod, "_enforce_code_ceiling", no_ceiling)
    monkeypatch.setattr(field_access, "require_rollout", require_rollout)
    return w


def _create(
    classes: list[str] | None, role: str = "viewer", *, replace: bool = False
) -> GrantsCreateInput:
    return GrantsCreateInput(
        org="o",
        namespace="ns",
        subject="alice",
        role=role,  # type: ignore[arg-type]
        field_classes=classes,
        replace=replace,
    )


async def test_the_classes_sent_are_written_and_answered_sorted(world: _World) -> None:
    out = await grants_mod.handle_grants_create(_create(["customer_id", "contact", "contact"]))
    assert out.field_classes == ["contact", "customer_id"]
    assert world.inserted[0]["field_classes"] == ["contact", "customer_id"]
    assert world.asks == [False]


async def test_a_class_the_deployment_does_not_define_is_refused_before_the_write(
    world: _World,
) -> None:
    with pytest.raises(ValidationError) as refused:
        await grants_mod.handle_grants_create(_create(["payroll"]))
    assert refused.value.extra["reason"] == "field_class_undefined"
    assert world.inserted == []


async def test_a_class_no_longer_defined_stays_on_the_grant_that_lists_it(
    world: _World,
) -> None:
    world.existing = GrantState("viewer", "ops", "active", None, None, ("contact", "payroll"))
    kept = await grants_mod.handle_grants_create(_create(["payroll", "customer_id"]))
    assert kept.field_classes == ["customer_id", "payroll"]
    world.existing = GrantState("viewer", "ops", "active", None, None, ("payroll",))
    dropped = await grants_mod.handle_grants_create(_create(["contact"]))
    assert dropped.field_classes == ["contact"]
    assert [r["field_classes"] for r in world.inserted] == [["customer_id", "payroll"], ["contact"]]


async def test_a_class_waits_until_every_replica_reads_them(world: _World) -> None:
    world.fleet_ready = False
    with pytest.raises(OverloadedError):
        await grants_mod.handle_grants_create(_create(["contact"]))
    assert world.inserted == []


async def test_an_undefined_class_is_refused_before_the_fleet_is_asked(world: _World) -> None:
    """Fails when a class that can never be written is answered with a retry while a
    rollout is in progress."""
    world.fleet_ready = False
    with pytest.raises(ValidationError) as refused:
        await grants_mod.handle_grants_create(_create(["payroll"]))
    assert refused.value.extra["reason"] == "field_class_undefined"
    assert (world.asks, world.inserted) == ([], [])


async def test_lowering_an_admin_checks_the_classes_before_taking_their_branches(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lowered admin is taken off the repository's other branches before the grant is
    written, so a refused class leaves them maintainer there: an undefined one before the
    fleet is asked, then one the fleet does not read yet on the process's cached answer.
    The write asks the fleet itself."""
    from server.code.app.index import maintainers

    taken: list[str] = []

    async def revoke(org: str, ns: str, subject: str, **_: Any) -> None:
        taken.append(subject)

    async def two_admins(*_a: Any, **_k: Any) -> int:
        return 2

    monkeypatch.setattr(maintainers, "revoke_repo_maintainer", revoke)
    monkeypatch.setattr(grants_repo, "count_active_admins", two_admins)
    world.existing = GrantState("admin", "ops", "active", None, None, ())
    with pytest.raises(ValidationError):
        await grants_mod.handle_grants_create(_create(["payroll"], replace=True))
    assert world.asks == []
    world.fleet_ready = False
    with pytest.raises(OverloadedError):
        await grants_mod.handle_grants_create(_create(["contact"], replace=True))
    assert taken == [] and world.inserted == [] and world.asks == [True]
    world.fleet_ready, world.asks = True, []
    out = await grants_mod.handle_grants_create(_create(["contact"], replace=True))
    assert taken == ["alice"] and out.field_classes == ["contact"]
    assert world.inserted[0]["role"] == "viewer"
    assert world.asks == [True, False]


async def test_a_write_that_names_none_keeps_the_grants_classes(world: _World) -> None:
    world.existing = GrantState("viewer", "ops", "active", None, None, ("contact",))
    out = await grants_mod.handle_grants_create(_create(None, role="writer"))
    assert out.field_classes == ["contact"]
    assert world.inserted[0]["field_classes"] == ["contact"]
    assert world.asks == []


async def test_an_empty_list_clears_them_without_waiting_for_the_fleet(world: _World) -> None:
    world.existing = GrantState("viewer", "ops", "active", None, None, ("contact",))
    world.fleet_ready = False
    out = await grants_mod.handle_grants_create(_create([]))
    assert out.field_classes == [] and world.inserted[0]["field_classes"] == []
    assert world.asks == []


async def test_the_list_answers_each_persons_classes_and_the_defined_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from server.identity.api.models_grants import GrantsListInput
    from server.identity.domain.grants import GrantPerson

    at = datetime(2030, 1, 2, tzinfo=UTC).replace(tzinfo=None)
    person = GrantPerson.from_row(
        {
            "subject": "alice",
            "role": "viewer",
            "status": "active",
            "pending_role": None,
            "pending_since": None,
            "granted_at": at,
            "granted_by": "ops",
            "also": [],
            "field_classes": ["contact"],
        }
    )

    async def people_page(*_a: Any, **_k: Any) -> list[GrantPerson]:
        return [person]

    async def no_aliases(*_a: Any, **_k: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(grants_repo, "people_page", people_page)
    monkeypatch.setattr(grants_mod.aliases, "alias_holders", no_aliases)
    out = await grants_mod.handle_grants_list(GrantsListInput(org="o", namespace="ns"))
    assert out.rows[0].field_classes == ["contact"]
    assert out.defined_field_classes == ["contact", "customer_id", "security_posture"]
