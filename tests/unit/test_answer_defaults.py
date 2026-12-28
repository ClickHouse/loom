"""A namespace's default answer set: stored as its admin wrote it (stripped, without
repeats or the namespace itself, bounded with the home by `assistant_max_namespaces`), a
change waits for every live replica to keep the column while a resend of the stored set
waits for nothing, and a reader who does not administer the namespace, or an admin under
a narrowed audience, is served only the members they reach; a list whose read of the sets
fails answers without them."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.reach import Audience, Reach, bound
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import answer_defaults, namespace_lifecycle
from server.identity.app import namespace as h
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit._fleet import heartbeats
from tests.unit.namespace_get_fake import get_namespace, registry_row
from tests.unit.principals import acting_as, principal

NOW = datetime(2026, 9, 28, 12, 0, 0)
STORED = ["docs-public", "docs-restricted"]
# What a registry row needs besides the set for `registry_row` to rebuild it.
ROW = {"tags": [], "conversation_logging_enabled": False}
GROUP = Reach(org="o", audience=Audience("group", name="g", sent="group:g"))


def test_a_set_is_stored_stripped_without_repeats_or_the_namespace_itself() -> None:
    sent = [" docs-public", "docs", "", "docs-public ", "docs-restricted", "  "]
    assert normalized(sent, namespace="docs", limit=16) == STORED
    assert normalized([], namespace="docs", limit=16) == []


def test_a_set_is_bounded_with_the_home_and_never_cut() -> None:
    fifteen = [f"ns-{i}" for i in range(15)]
    assert normalized([*fifteen, "docs"], namespace="docs", limit=16) == fifteen
    with pytest.raises(ValidationError) as over:
        normalized([*fifteen, "ns-15"], namespace="docs", limit=16)
    assert over.value.extra == {"reason": "namespaces_over_limit", "count": 17, "limit": 16}
    assert over.value.message == (
        "a default answer set holds at most 15 namespaces besides this one"
    )


def test_the_bound_is_the_servers_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "assistant_max_namespaces", 3)
    inp = NamespaceRegisterInput(
        org="o", namespace="docs", owner_email="o@x", assistant_default_namespaces=STORED
    )
    assert answer_defaults.sent(inp) == STORED
    with pytest.raises(ValidationError):
        answer_defaults.sent(
            inp.model_copy(update={"assistant_default_namespaces": [*STORED, "x"]})
        )
    assert (
        answer_defaults.sent(inp.model_copy(update={"assistant_default_namespaces": None})) is None
    )


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The live fleet's heartbeats at the set's migration (`_fleet.heartbeats`)."""
    return heartbeats(monkeypatch, ANSWER_DEFAULTS_MIGRATION)


@pytest.mark.parametrize("version", [0, -1])
async def test_a_change_waits_for_every_replica_to_keep_the_column(
    fleet: list[int], version: int
) -> None:
    fleet[0] = version
    with pytest.raises(OverloadedError) as refused:
        await answer_defaults.admit(["docs-public"], {"assistant_default_namespaces": STORED}, None)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    assert str(refused.value) == machines.ROLLOUT_INCOMPLETE
    # A fresh namespace's first set is a change too.
    with pytest.raises(OverloadedError):
        await answer_defaults.admit(STORED, None, None)


async def test_a_resend_or_no_set_reads_no_fleet(fleet: list[int]) -> None:
    fleet[0] = 0
    await answer_defaults.admit(list(STORED), {"assistant_default_namespaces": STORED}, None)
    await answer_defaults.admit(None, {"assistant_default_namespaces": STORED}, None)
    await answer_defaults.admit([], None, None)
    assert fleet == [0], "no heartbeat was read"


async def test_the_fleet_at_the_migration_admits_a_change(fleet: list[int]) -> None:
    await answer_defaults.admit([], {"assistant_default_namespaces": STORED}, None)
    assert len(fleet) == 2


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    inp = NamespaceRegisterInput(org="o", namespace="docs", owner_email="o@x", **kw)
    return h.registry_row(inp, existing, NOW)


def test_register_keeps_the_stored_set_when_the_field_is_left_out() -> None:
    stored = {**ROW, "assistant_default_namespaces": STORED}
    assert _row(stored, description="notes")["assistant_default_namespaces"] == STORED
    assert _row(stored, assistant_default_namespaces=None)["assistant_default_namespaces"] == STORED
    assert _row(None)["assistant_default_namespaces"] == []


def test_register_stores_a_set_sent_as_normalized_and_clears_on_an_empty_one() -> None:
    stored = {**ROW, "assistant_default_namespaces": STORED}
    sent = _row(stored, assistant_default_namespaces=["docs", "wiki", "wiki"])
    assert sent["assistant_default_namespaces"] == ["wiki"]
    assert _row(stored, assistant_default_namespaces=[])["assistant_default_namespaces"] == []


def test_the_collection_call_takes_the_set_as_register_does() -> None:
    inp = CollectionSettingsSetInput(
        org="o", namespace="col-docs", assistant_default_namespaces=["col-docs", "wiki"]
    )
    assert answer_defaults.sent(inp) == ["wiki"]


@pytest.fixture
def reach(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The caller reaches `docs-public` and `wiki` as a viewer; `docs-unverified` cannot
    be checked. Returns each namespace the gate was asked."""
    asked: list[str] = []

    async def row_reach(_org: str, namespace: str, _role: Any) -> bool | None:
        asked.append(namespace)
        if namespace == "docs-unverified":
            return None
        return namespace in {"docs-public", "wiki"}

    monkeypatch.setattr(namespace_lifecycle.authz, "row_reach", row_reach)
    return asked


async def test_a_reader_who_is_no_admin_is_served_only_the_members_they_reach(
    reach: list[str],
) -> None:
    stored = ["docs-restricted", "docs-public", "docs-unverified"]
    served = await answer_defaults.served(stored, namespace_lifecycle.reach_of("o"), admin=False)
    assert served == ["docs-public"]
    assert sorted(reach) == sorted(stored)


async def test_a_member_the_replacements_named_is_not_asked_again(reach: list[str]) -> None:
    """`namespace.get` serves the replacements and the set through one reach."""
    shared = namespace_lifecycle.reach_of("o")
    assert await namespace_lifecycle.served_preferred(["wiki/handbook"], shared) == [
        "wiki/handbook"
    ]
    assert await answer_defaults.served(["wiki", "docs-public"], shared, admin=False) == [
        "wiki",
        "docs-public",
    ]
    assert reach == ["wiki", "docs-public"]


async def test_an_admin_is_served_the_whole_set_and_no_member_is_checked(
    reach: list[str],
) -> None:
    shared = namespace_lifecycle.reach_of("o")
    assert await answer_defaults.served(STORED, shared, admin=True) == STORED
    assert await answer_defaults.served([], shared, admin=False) == []
    assert reach == []


@pytest.mark.parametrize("audience", [None, GROUP], ids=["own", "group"])
@pytest.mark.parametrize("admin", [True, False, ConnectionError("grants unread")])
async def test_namespace_get_serves_the_opt_out_list_exactly_with_the_whole_set(
    reach: list[str],
    monkeypatch: pytest.MonkeyPatch,
    admin: bool | Exception,
    audience: Reach | None,
) -> None:
    """The dashboard's Answers tab (`ChecklistControl` in FieldControl.tsx) lets a caller
    save the set only when `namespace.get` served them the attribution opt-out list: a set
    served filtered would lose, on save, every member the caller was not shown. Both go to
    an admin alone, and under an audience that narrows the request (a token's
    `aud_principal`) to no one, so the list comes exactly with the whole set, and a check
    that fails serves neither."""

    async def is_admin(*_a: Any, **_kw: Any) -> bool:
        if isinstance(admin, Exception):
            raise admin
        return admin

    monkeypatch.setattr(h, "_is_admin", is_admin)
    row = registry_row(assistant_default_namespaces=STORED, attribution_opt_out="[]")
    narrowed = bound(audience) if audience else nullcontext()
    with acting_as(principal(org="o", namespaces=("n",))), narrowed:
        out = await get_namespace(monkeypatch, row)
    whole = admin is True and audience is None
    assert (out.attribution_opt_out is not None) is whole
    assert out.assistant_default_namespaces == (STORED if whole else ["docs-public"])


async def test_a_page_of_collections_reaches_each_member_once(
    reach: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    held = {
        "col-a": ["docs-restricted", "wiki"],
        "col-b": ["wiki", "docs-public"],
        "col-c": ["docs-restricted"],
    }

    async def stored(org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        assert org == "o"
        return {n: held[n] for n in names if n in held}

    monkeypatch.setattr(namespaces_repo, "answer_defaults", stored)
    served = await answer_defaults.served_rows("o", ["col-a", "col-b", "col-c", "col-d"], ["col-c"])
    assert served == {
        "col-a": ["wiki"],
        "col-b": ["wiki", "docs-public"],
        "col-c": ["docs-restricted"],
    }
    assert sorted(reach) == ["docs-public", "docs-restricted", "wiki"]


async def test_an_admin_under_a_narrowed_audience_is_served_only_the_members_reached(
    reach: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin's read for an audience names a member that audience cannot
    read: under a narrowed audience the set is served as to any reader, through the reach
    that carries the audience."""
    stored = ["docs-restricted", "docs-public"]
    with bound(GROUP):
        served = await answer_defaults.served(stored, namespace_lifecycle.reach_of("o"), admin=True)
    assert served == ["docs-public"] and sorted(reach) == sorted(stored)

    async def rows(_org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        return dict.fromkeys(names, stored)

    monkeypatch.setattr(namespaces_repo, "answer_defaults", rows)
    with bound(GROUP):
        page = await answer_defaults.served_rows("o", ["col-a", "col-b"], ["col-a"])
    assert page == {"col-a": ["docs-public"], "col-b": ["docs-public"]}


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch, reach: list[str]) -> dict[str, Any]:
    """A `collection.list` page of `col-a`, which the caller administers, and `col-b`,
    which it reads, each holding `docs-restricted` and `wiki`; a value set under `"error"`
    is raised by the read of the sets."""
    from server.identity.app import collections

    page = {"col-a": Role.ADMIN, "col-b": Role.VIEWER}
    held: dict[str, Any] = {
        "col-a": ["docs-restricted", "wiki"],
        "col-b": ["docs-restricted", "wiki"],
    }

    async def tree(_org: str) -> Any:
        return SimpleNamespace(parent=dict.fromkeys(page, ""))

    async def readable(*_a: Any) -> list[str]:
        return list(page)

    async def roles(_auth: Any, _org: str, names: list[str]) -> dict[str, Role | None]:
        return {n: page[n] for n in names}

    async def labels(_org: str, _names: list[str]) -> dict[str, Any]:
        return {}

    async def stored(_org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        if "error" in held:
            raise held["error"]
        return {n: held[n] for n in names if n in held}

    monkeypatch.setattr(collections, "current_auth", lambda: object())
    monkeypatch.setattr(collections.sharing, "tree", tree)
    monkeypatch.setattr(collections.sharing, "readable", readable)
    monkeypatch.setattr(collections.sharing, "roles", roles)
    monkeypatch.setattr(collections.namespaces_repo, "labels", labels)
    monkeypatch.setattr(namespaces_repo, "answer_defaults", stored)
    return held


async def _listed() -> list[Any]:
    from server.identity.api.models_collections import CollectionListInput
    from server.identity.app import collections

    return (await collections.handle_collection_list(CollectionListInput(org="o"))).collections


async def _listed_sets() -> dict[str, list[str]]:
    return {c.namespace: c.assistant_default_namespaces for c in await _listed()}


async def test_a_collection_list_serves_each_set_by_the_callers_role(
    listed: dict[str, Any],
) -> None:
    assert await _listed_sets() == {"col-a": ["docs-restricted", "wiki"], "col-b": ["wiki"]}


@pytest.mark.parametrize("audience", [None, GROUP], ids=["own", "group"])
async def test_a_collection_list_serves_the_opt_out_list_exactly_with_the_whole_set(
    listed: dict[str, Any], monkeypatch: pytest.MonkeyPatch, audience: Reach | None
) -> None:
    """As `namespace.get`: the collection the caller administers comes with its opt-out list
    and its whole set, and under an audience that narrows the request with neither, its
    list not even read."""
    asked: list[str] = []

    async def opt_outs(_org: str, names: list[str], **_: Any) -> dict[str, str]:
        asked.extend(names)
        return dict.fromkeys(names, "[]")

    monkeypatch.setattr(namespaces_repo, "opt_out_lists", opt_outs)
    with bound(audience) if audience else nullcontext():
        page = {
            c.namespace: (c.attribution_opt_out, c.assistant_default_namespaces)
            for c in await _listed()
        }
    admin: tuple[list[Any] | None, list[str]] = (
        ([], ["docs-restricted", "wiki"]) if audience is None else (None, ["wiki"])
    )
    assert page == {"col-a": admin, "col-b": (None, ["wiki"])}
    assert asked == (["col-a"] if audience is None else [])


async def test_a_failed_read_of_the_sets_answers_a_partial_page(listed: dict[str, Any]) -> None:
    """Fails when the list fails with the read of the sets, answers a set it did not
    read, or carries no note."""
    listed["error"] = ConnectionError("the registry could not be read")
    degradations.begin()
    assert await _listed_sets() == {"col-a": [], "col-b": []}
    assert "collection.list: answer_defaults_unread (ConnectionError)" in degradations.current()


async def test_an_answer_reads_the_stored_set_and_none_for_a_namespace_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stored(_org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        return {"docs": STORED} if "docs" in names else {}

    monkeypatch.setattr(namespaces_repo, "answer_defaults", stored)
    assert await answer_defaults.stored("o", "docs") == STORED
    assert await answer_defaults.stored("o", "elsewhere") == []
