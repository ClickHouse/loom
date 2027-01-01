"""Who may declassify: a person who reads each dropped namespace (else it is missing) and
holds its declassify role (else 403 naming it); a lapsed filter with no role answers an
empty selection; a review is the target's admins' or declassify-role holders'."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import sharing
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core.errors import AuthInsufficientError, NotFoundError
from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.app import declassify
from server.memory.store import declassify as store
from server.operations.base import Role
from tests.unit.principals import acting_as, principal

HANDLE = declassify.handle_governance_declassify.__wrapped__  # type: ignore[attr-defined]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Reach by (namespace, role), roles by namespace, groups of the caller, a person `ana`
    of acme."""
    state: dict[str, Any] = {"reach": {}, "roles": {}, "groups": [], "rule": "person"}

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return state["reach"].get((ns, role), False)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {
            n: NamespaceLabelFacts(declassify_role=state["roles"].get(n, "admin")) for n in names
        }

    async def groups_of(org: str, subject: str) -> list[str]:
        return list(state["groups"])

    async def select(*a: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(declassify.authz, "row_reach", row_reach)
    monkeypatch.setattr(declassify.namespace_labels, "facts", facts)
    monkeypatch.setattr(declassify.namespace_labels, "settings_of", facts)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    monkeypatch.setattr(declassify.run_reads, "claims_of", lambda auth: None)
    monkeypatch.setattr(
        declassify.label_rules, "writer_of", lambda claims: (state["rule"], "person")
    )
    monkeypatch.setattr(store, "select", select)
    with acting_as(principal(subject="ana", service_account=False)):
        yield state


def _body(**fields: Any) -> GovernanceDeclassifyInput:
    return GovernanceDeclassifyInput(org="acme", namespace="team", **fields)


async def test_an_unreadable_namespace_is_missing(world: dict[str, Any]) -> None:
    with pytest.raises(NotFoundError) as e:
        await HANDLE(_body(run="r1", drop_namespaces=["legal"]))
    assert e.value.message == "namespace 'legal' not found"


async def test_a_reader_without_the_role_is_refused_naming_it(world: dict[str, Any]) -> None:
    world["reach"][("legal", Role.VIEWER)] = True
    with pytest.raises(AuthInsufficientError) as e:
        await HANDLE(_body(run="r1", drop_namespaces=["legal"]))
    assert e.value.message == "Declassifying 'legal' needs its declassify role (admin)."


async def test_the_admin_role_and_a_group_role_pass(world: dict[str, Any]) -> None:
    world["reach"][("legal", Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    out = await HANDLE(_body(run="r1", drop_namespaces=["legal"]))
    assert (out.count, out.dropped_namespaces) == (0, ["legal"])
    world["reach"][("eng", Role.VIEWER)] = True
    world["roles"]["eng"] = "group:reviewers"
    with pytest.raises(AuthInsufficientError):
        await HANDLE(_body(run="r1", drop_namespaces=["eng"]))
    world["groups"] = ["group:reviewers"]
    assert (await HANDLE(_body(run="r1", drop_namespaces=["eng"]))).count == 0


async def test_a_bot_is_refused(world: dict[str, Any]) -> None:
    world["rule"] = "bot"
    with pytest.raises(AuthInsufficientError) as e:
        await HANDLE(_body(run="r1", drop_namespaces=["legal"]))
    assert e.value.message == declassify.BOT_TEXT


async def test_an_implied_drop_with_no_role_answers_empty(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.label_scope import Primitives, SummaryEntry

    async def entries_of(org: str, targets: Any) -> tuple[SummaryEntry, ...]:
        return (SummaryEntry(target="team", namespace="legal", incarnation=0, rule="public"),)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives()  # nothing granted: the entry lapsed

    monkeypatch.setattr(declassify.namespace_labels, "entries_of", entries_of)
    monkeypatch.setattr(declassify.namespace_labels, "primitives", primitives)
    out = await HANDLE(_body(filter={"lapsed": True}))
    assert (out.count, out.titles, out.unreadable, out.dropped_namespaces) == (0, [], [], [])
    assert len(out.preview_sha256) == 64


async def test_a_review_is_the_targets_admins_or_declassify_holders(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime

    async def last_review(*a: Any, **kw: Any) -> datetime:
        return datetime(1970, 1, 1)

    async def declared(*a: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(store, "last_review", last_review)
    monkeypatch.setattr(store, "declared", declared)
    world["reach"][("team", Role.VIEWER)] = True
    with pytest.raises(AuthInsufficientError) as e:
        await HANDLE(_body(run="r1", reviewed=True))
    assert e.value.message == (
        "Reviewing the Declared complete writes of 'team' needs admin or its declassify role."
    )
    world["roles"]["team"] = "group:reviewers"
    world["groups"] = ["group:reviewers"]
    assert (await HANDLE(_body(run="r1", reviewed=True))).count == 0
    world["groups"] = []
    world["reach"][("team", Role.ADMIN)] = True
    assert (await HANDLE(_body(run="r1", reviewed=True))).count == 0
