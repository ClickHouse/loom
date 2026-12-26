"""The people who read a namespace, as a write drawn from per-item reads counts them
(`server.identity.app.readers.people_reading`): grants on the namespace and the collections
above it, groups expanded one level, and the grants whose people no list names left
uncounted, a public grant on the namespace alone."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from server.auth import sharing
from server.identity.app import readers
from server.identity.store import grants as grants_repo

ORG = "acme"


class Grants:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {"team": "dept"}
        self.grants: dict[str, dict[str, int]] = {}
        self.members: dict[str, list[str]] = {}
        self.lineages: list[list[str]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Grants:
    w = Grants()

    async def tree(org: str) -> sharing.Tree:
        return sharing.Tree(parent=dict(w.parent))

    async def lineage_grants(org: str, namespaces: list[str], **_: Any) -> list[Any]:
        w.lineages.append(list(namespaces))
        return [(n, s, r) for n in namespaces for s, r in w.grants.get(n, {}).items()]

    async def members_by_group(org: str, groups: Iterable[str]) -> dict[str, list[str]]:
        return {g: w.members.get(g, []) for g in groups}

    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(grants_repo, "lineage_grants", lineage_grants)
    monkeypatch.setattr(sharing, "members_by_group", members_by_group)
    return w


async def test_people_are_read_from_the_namespace_and_its_collections(world: Grants) -> None:
    world.grants = {"team": {"ada@example.com": 1}, "dept": {"bo@example.com": 2}}
    assert await readers.people_reading(ORG, "team") == {"ada@example.com", "bo@example.com"}
    assert world.lineages == [["team", "dept"]]


async def test_a_groups_members_are_its_readers(world: Grants) -> None:
    world.grants = {"team": {"group:eng": 1, "ada@example.com": 1}}
    world.members = {"group:eng": ["cy@example.com", "ada@example.com"]}
    assert await readers.people_reading(ORG, "team") == {"ada@example.com", "cy@example.com"}


async def test_bots_and_service_accounts_read_for_no_person(world: Grants) -> None:
    world.grants = {"team": {"sa:helper": 2, "ada@example.com": 1, "group:eng": 1}}
    world.members = {"group:eng": ["sa:builder"]}
    assert await readers.people_reading(ORG, "team") == {"ada@example.com"}


@pytest.mark.parametrize("subject", ["everyone", "*", "agent:support"])
async def test_a_grant_whose_people_no_list_names_leaves_them_uncounted(
    world: Grants, subject: str
) -> None:
    world.grants = {"dept": {subject: 1}, "team": {"ada@example.com": 1}}
    assert await readers.people_reading(ORG, "team") is None


async def test_a_public_grant_counts_on_its_own_collection_alone(world: Grants) -> None:
    """The public reads the collection granted to it, never one under it
    (`sharing.reach_map`): its grant on the namespace leaves the readers uncounted, its
    grant on a collection above adds no reader."""
    world.grants = {"dept": {"public": 1}, "team": {"ada@example.com": 1}}
    assert await readers.people_reading(ORG, "team") == {"ada@example.com"}
    world.grants = {"team": {"public": 1, "ada@example.com": 1}}
    assert await readers.people_reading(ORG, "team") is None


async def test_a_group_that_holds_a_group_leaves_them_uncounted(world: Grants) -> None:
    world.grants = {"team": {"group:eng": 1}}
    world.members = {"group:eng": ["group:infra"]}
    assert await readers.people_reading(ORG, "team") is None


async def test_past_the_bound_the_readers_are_uncounted(
    world: Grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "READERS_EXPAND_MAX", 2)
    world.grants = {"team": {f"p{i}@example.com": 1 for i in range(3)}}
    assert await readers.people_reading(ORG, "team") is None
    world.grants = {"team": {f"p{i}@example.com": 1 for i in range(2)}}
    assert await readers.people_reading(ORG, "team") == {"p0@example.com", "p1@example.com"}
