"""The field classes a request reads unmasked: every one for an admin of the namespace,
else those its grants list, no more than any other party of the read reads."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, field_access, reach, sharing
from server.core import grant_cache
from server.core.field_classes import EVERY, Held
from server.operations.base import Role
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "support"


class _World:
    def __init__(self) -> None:
        self.admin: bool | None = False  # None: the gate could not verify the verdict
        # subject -> namespace -> (rank, classes)
        self.grants: dict[str, dict[str, tuple[int, frozenset[str]]]] = {}
        self.bound: reach.Reach | None = None
        self.creators: dict[str, str] = {}
        self.collection: dict[str, frozenset[str]] = {}  # principal -> classes there

    def grant(self, subject: str, *classes: str, rank: int = 1, ns: str = NS) -> None:
        self.grants.setdefault(subject, {})[ns] = (rank, frozenset(classes))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        return w.admin

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        held = w.grants.get(subject, {})
        return grant_cache.GrantMap(
            ranks={ns: rank for ns, (rank, _) in held.items()},
            classes={ns: c for ns, (_, c) in held.items() if c},
        )

    async def subject_grant_role(org: str, namespace: str, subject: str) -> Role | None:
        return None

    async def inheriting_creator(org: str, subject: str) -> str | None:
        return w.creators.get(subject)

    async def granted_classes(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        found: frozenset[str] = frozenset()
        for s in subjects:
            found |= w.collection.get(s, frozenset())
        return found

    async def principals(auth: Any, org: str) -> list[str]:
        return [auth.subject, "everyone"]

    async def groups_of(org: str, subject: str) -> list[str]:
        return []

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "subject_grant_role", subject_grant_role)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(field_access, "inheriting_creator", inheriting_creator)
    monkeypatch.setattr(reach, "current", lambda: w.bound)
    monkeypatch.setattr(sharing, "granted_classes", granted_classes)
    monkeypatch.setattr(sharing, "principals", principals)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return w


async def test_an_admin_of_the_namespace_reads_every_class(world: _World) -> None:
    world.admin = True
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == EVERY


async def test_the_servers_own_work_reads_every_class(world: _World) -> None:
    with acting_as(None):
        assert await field_access.held(ORG, NS) == EVERY


async def test_a_member_reads_the_classes_its_grant_lists(world: _World) -> None:
    world.grant("jdoe", "contact")
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        assert await field_access.held(ORG, "other") == Held(False, frozenset())


async def test_a_delegated_token_reads_its_creators_classes_not_its_own(world: _World) -> None:
    world.grant("sa:bot", "contact", "customer_id")
    world.grant("jdoe", "customer_id")
    with acting_as(principal("viewer", subject="sa:bot", creator="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_service_account_with_no_grant_reads_the_creator_it_inherits_from(
    world: _World,
) -> None:
    world.grant("jdoe", "contact")
    world.creators["sa:ci"] = "jdoe"
    with acting_as(principal("viewer", subject="sa:ci")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_read_through_a_bot_shows_only_what_the_bot_reads_too(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("sa:helper", "contact")
    auth = principal("viewer", subject="jdoe", impersonated_by="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.bot == "helper"  # the reach names the bot, not its subject
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_bots_own_token_reads_the_classes_its_grant_lists(world: _World) -> None:
    world.grant("sa:helper", "contact")
    auth = principal("viewer", subject="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_an_agent_of_a_bot_reads_only_what_the_bot_reads_too(world: _World) -> None:
    world.grant("sa:helper:triage", "contact", "customer_id")
    world.grant("sa:helper", "customer_id")
    auth = principal("viewer", subject="sa:helper:triage")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_bot_holding_a_persons_delegation_reads_what_both_read(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("sa:helper", "contact", "security_posture")
    auth = principal("viewer", subject="jdoe", act="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.mode == "delegated"
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_narrowed_audience_shows_only_what_its_principals_read(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.collection["group:eng"] = frozenset({"customer_id"})
    world.bound = reach.Reach(ORG, audience=reach.Audience("group", "eng", "group:eng"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_collection_reads_the_classes_of_every_principal_the_token_holds(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharing, "is_collection", lambda ns: True)
    world.collection = {"jdoe": frozenset({"contact"}), "everyone": frozenset({"customer_id"})}
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, "col-x") == Held(
            False, frozenset({"contact", "customer_id"})
        )


async def test_a_grant_map_that_cannot_be_read_refuses_the_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, subject: str) -> grant_cache.GrantMap:
        raise ConnectionError("down")

    monkeypatch.setattr(grant_cache, "grant_map", down)
    with acting_as(principal("viewer", subject="jdoe")), pytest.raises(ConnectionError):
        await field_access.held(ORG, NS)


async def test_an_admin_verdict_that_could_not_be_verified_is_no_admin(world: _World) -> None:
    world.admin = None
    world.grant("jdoe", "contact")
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_token_capped_below_admin_reads_only_the_classes_its_admin_grant_lists(
    world: _World,
) -> None:
    """The gate says the token is no admin (its claim caps it); the grant row says admin.
    The classes come from the grant, never from re-deriving admin from it."""
    world.grant("jdoe", "contact", rank=int(Role.ADMIN))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_person_audience_shows_only_what_that_person_reads(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("ann", "customer_id")
    world.bound = reach.Reach(ORG, audience=reach.Audience("user", "ann", "user:ann"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_public_audience_shows_no_class(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.bound = reach.Reach(ORG, audience=reach.Audience("public", "", "public"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset())
