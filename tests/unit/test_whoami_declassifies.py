"""`whoami.declassifies`: true only for a caller with labelled outputs to review, never for
every admin and never under the bot rules; false, never a failed `whoami`, while a read it
needs fails."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels, sharing
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.operations.base import Role


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"reach": {}, "facts": {}, "names": ReviewNames(), "groups": []}

    async def claims_reach(claims: Any, org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return state["reach"].get((ns, role), False)

    async def review_names(org: str) -> ReviewNames:
        return state["names"]

    async def org_state(org: str) -> Any:
        return SimpleNamespace(settings=state["facts"])

    async def incarnations(org: str, names: Any) -> dict[str, int]:
        return {}

    async def groups_of(org: str, subject: str) -> list[str]:
        if isinstance(state["groups"], Exception):
            raise state["groups"]
        return list(state["groups"])

    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(namespace_labels, "review_names", review_names)
    monkeypatch.setattr(namespace_labels, "_state", org_state)
    monkeypatch.setattr(namespace_labels, "_incarnations", incarnations)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return state


AUTH = SimpleNamespace(org="acme", subject="ana")


async def test_false_for_an_admin_in_an_org_with_nothing_to_review(world: dict[str, Any]) -> None:
    world["reach"] = {("team", Role.VIEWER): True, ("team", Role.ADMIN): True}
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_true_for_a_member_of_a_collections_declassify_group(
    world: dict[str, Any],
) -> None:
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}))
    world["facts"] = {"legal": NamespaceLabelFacts(declassify_role="group:reviewers")}
    world["reach"] = {("legal", Role.VIEWER): True}
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]
    world["groups"] = ["group:reviewers"]
    assert await namespace_labels.declassifies(AUTH) is True  # type: ignore[arg-type]


async def test_true_for_the_admin_of_a_target_that_asks_for_review(
    world: dict[str, Any],
) -> None:
    world["names"] = ReviewNames(review=frozenset({"team"}))
    world["reach"] = {("team", Role.ADMIN): True}
    assert await namespace_labels.declassifies(AUTH) is True  # type: ignore[arg-type]


async def test_false_under_the_bot_rules(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world["names"] = ReviewNames(review=frozenset({"team"}))
    world["reach"] = {("team", Role.ADMIN): True}
    monkeypatch.setattr(namespace_labels, "_bot_of", lambda auth: "sa:bot")
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]


async def test_false_while_the_callers_groups_cannot_be_read(world: dict[str, Any]) -> None:
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}))
    world["facts"] = {"legal": NamespaceLabelFacts(declassify_role="group:reviewers")}
    world["reach"] = {("legal", Role.VIEWER): True}
    world["groups"] = RuntimeError("the grant store cannot be read")
    assert await namespace_labels.declassifies(AUTH) is False  # type: ignore[arg-type]
