"""`sharing.person_role`: the role a person's own grants give them, read with no request
auth, for a pass that decides for a person who is not calling."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import aliases, authz, sharing
from server.core import grant_cache
from server.core.grant_cache import GrantMap
from server.core.principals import personal_name
from server.operations.base import Role

ORG = "acme"


@pytest.fixture
def org_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The org's tree, groups, grant maps, plain-namespace grants and alias ties, served
    instead of the stores."""
    state: dict[str, Any] = {
        "tree": sharing.Tree(parent={"col-eng": "", "col-eng-docs": "col-eng"}),
        "groups": {"user:alice": ["group:writers"]},
        "grants": {},
        # (namespace, lowered spelling) -> role
        "plain": {},
        "aliases": {"user:alice": ["user:alice", "alice@example.com"]},
    }

    async def _tree_of(org: str) -> sharing.Tree:
        return state["tree"]

    async def _groups(org: str, principal: str) -> list[str]:
        return state["groups"].get(principal, [])

    async def _map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks=state["grants"].get(subject, {}))

    async def _aliases_of(org: str, subject: str, **_: Any) -> list[str]:
        return state["aliases"].get(subject, [subject])

    async def _read_grant_role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        roles = [state["plain"].get((namespace, s.lower())) for s in spellings]
        held = [r for r in roles if r is not None]
        return max(held, key=lambda r: r.value) if held else None

    monkeypatch.setattr(sharing, "tree", _tree_of)
    monkeypatch.setattr(sharing, "groups_of", _groups)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    monkeypatch.setattr(aliases, "aliases_of", _aliases_of)
    monkeypatch.setattr(authz, "read_grant_role", _read_grant_role)
    return state


def _role(person: str, namespace: str) -> Role | None:
    return asyncio.run(sharing.person_role(ORG, person, namespace))


def test_a_grant_on_an_ancestor_collection_reaches_its_child(org_state: dict[str, Any]) -> None:
    org_state["grants"] = {"user:alice": {"col-eng": 1}}
    assert _role("user:alice", "col-eng-docs") is Role.VIEWER
    assert _role("user:bob", "col-eng-docs") is None


def test_a_group_grant_counts_for_its_members(org_state: dict[str, Any]) -> None:
    org_state["grants"] = {"group:writers": {"col-eng-docs": 2}}
    assert _role("user:alice", "col-eng-docs") is Role.WRITER
    assert _role("user:bob", "col-eng-docs") is None


def test_a_collection_outside_the_tree_admits_nobody(org_state: dict[str, Any]) -> None:
    org_state["grants"] = {"user:alice": {"col-gone": 3}}
    assert _role("user:alice", "col-gone") is None


def test_a_plain_namespace_grant_counts_under_an_alias_spelling(
    org_state: dict[str, Any],
) -> None:
    org_state["plain"] = {("team-docs", "alice@example.com"): Role.VIEWER}
    assert _role("user:alice", "team-docs") is Role.VIEWER
    assert _role("user:bob", "team-docs") is None


def test_a_personal_collection_is_its_owners_alone(org_state: dict[str, Any]) -> None:
    own = personal_name(ORG, "user:alice")
    assert _role("user:alice", own) is Role.ADMIN
    assert _role("user:bob", own) is None


def test_a_failed_grant_read_raises(
    org_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(org: str, namespace: str, spellings: list[str]) -> Role | None:
        raise ConnectionError("grants unread")

    monkeypatch.setattr(authz, "read_grant_role", _broken)
    with pytest.raises(ConnectionError):
        _role("user:alice", "team-docs")


def test_a_failed_collection_read_raises(
    org_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(org: str, subject: str) -> GrantMap:
        raise ConnectionError("grant map unread")

    monkeypatch.setattr(grant_cache, "grant_map", _broken)
    with pytest.raises(ConnectionError):
        _role("user:alice", "col-eng-docs")


def test_a_failed_alias_read_raises_rather_than_answering_the_subjects_own_grants(
    org_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subject's own spelling holds a grant: a failed directory read still raises, so
    a pass never decides on fewer spellings than the person has."""
    org_state["plain"] = {("team-docs", "user:alice"): Role.VIEWER}

    async def _broken(org: str, subject: str, **_: Any) -> list[str]:
        raise ConnectionError("directory unread")

    monkeypatch.setattr(aliases, "aliases_of", _broken)
    with pytest.raises(ConnectionError):
        _role("user:alice", "team-docs")
