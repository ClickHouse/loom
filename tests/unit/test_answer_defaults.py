"""A namespace's default answer set: stored as its admin wrote it (stripped, without
repeats or the namespace itself, bounded with the home by `assistant_max_namespaces`), a
change waits for every live replica to keep the column while a resend of the stored set
waits for nothing, and a reader who does not administer the namespace, or an admin under
a narrowed audience, is served only the members they reach; a list whose read of the sets
fails answers null for them, and an answer reads its set as the last save left it."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.reach import Audience, Reach, bound
from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import answer_defaults, namespace_lifecycle
from server.identity.app import namespace as h
from server.identity.app.answer_defaults import FIELD
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit import test_namespace_get_classification as namespace_get
from tests.unit._fleet import heartbeats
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


def test_the_personal_alias_is_refused_since_it_names_no_namespace() -> None:
    """Fails when a stored `@me` is accepted: no namespace takes the name, so every answer
    would count it unread."""
    inp = CollectionSettingsSetInput(
        org="o", namespace="col-a", assistant_default_namespaces=["docs-public", " @me "]
    )
    with pytest.raises(ValidationError) as refused:
        answer_defaults.sent(inp)
    assert refused.value.message == (
        "@me names the asker's personal collection only in a request; "
        "a default answer set names namespaces"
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


@pytest.mark.parametrize("admin", [True, False, ConnectionError("grants unread")])
async def test_namespace_get_serves_the_opt_out_list_exactly_with_the_whole_set(
    reach: list[str], monkeypatch: pytest.MonkeyPatch, admin: bool | Exception
) -> None:
    """The dashboard's Answers tab (`ChecklistControl` in FieldControl.tsx) lets a caller
    save the set only when `namespace.get` served them the attribution opt-out list: a set
    served filtered would lose, on save, every member the caller was not shown. To a request
    that names no audience, as the dashboard's, one admin check serves both, so the list
    comes exactly with the whole set, and a check that fails serves neither."""

    async def is_admin(*_a: Any, **_kw: Any) -> bool:
        if isinstance(admin, Exception):
            raise admin
        return admin

    monkeypatch.setattr(h, "_is_admin", is_admin)
    row = namespace_get._row("standard") | {
        "assistant_default_namespaces": STORED,
        "attribution_opt_out": "[]",
    }
    with acting_as(principal(org="o", namespaces=("n",))):
        out = await namespace_get._get(monkeypatch, row)
    whole = admin is True
    assert (out.attribution_opt_out is not None) is whole
    assert out.assistant_default_namespaces == (STORED if whole else ["docs-public"])


async def test_a_page_of_collections_reaches_each_member_once(reach: list[str]) -> None:
    """`collection.list` serves the replacements and the sets of a page through one reach,
    so a member a replacement named is not asked again."""
    rows: dict[str, dict[str, Any]] = {
        "col-a": {FIELD: ["docs-restricted", "wiki"], "preferred_namespaces": ["wiki/handbook"]},
        "col-b": {FIELD: ["wiki", "docs-public"]},
        "col-c": {FIELD: ["docs-restricted"]},
        "col-d": {FIELD: None},
    }
    shared = namespace_lifecycle.reach_of("o")
    lifecycles = await namespace_lifecycle.served_rows(rows, shared)
    assert lifecycles["col-a"]["preferred_namespaces"] == ["wiki/handbook"]
    assert reach == ["wiki"]
    served = await answer_defaults.served_rows(rows, ["col-c"], shared)
    assert served == {
        "col-a": ["wiki"],
        "col-b": ["wiki", "docs-public"],
        "col-c": ["docs-restricted"],
        "col-d": [],
    }
    assert sorted(reach) == ["docs-public", "docs-restricted", "wiki"]


async def test_an_admin_under_a_narrowed_audience_is_served_only_the_members_reached(
    reach: list[str],
) -> None:
    """Fails when an admin's read for an audience names a member that audience cannot
    read: under a narrowed audience the set is served as to any reader, through the reach
    that carries the audience."""
    stored = ["docs-restricted", "docs-public"]
    with bound(GROUP):
        served = await answer_defaults.served(stored, namespace_lifecycle.reach_of("o"), admin=True)
    assert served == ["docs-public"] and sorted(reach) == sorted(stored)

    rows = dict.fromkeys(["col-a", "col-b"], {FIELD: stored})
    with bound(GROUP):
        page = await answer_defaults.served_rows(rows, ["col-a"], namespace_lifecycle.reach_of("o"))
    assert page == {"col-a": ["docs-public"], "col-b": ["docs-public"]}


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch, reach: list[str]) -> dict[str, Any]:
    """A `collection.list` page of `col-a`, which the caller administers, and `col-b`,
    which it reads, each holding `docs-restricted` and `wiki`; a value set under `"error"`
    is raised by the page's directory read, which holds the sets."""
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

    async def directory_columns(
        _org: str, names: list[str], columns: tuple[str, ...], **_: Any
    ) -> dict[str, dict[str, Any]]:
        if "error" in held:
            raise held["error"]
        return {n: dict.fromkeys(columns) | {FIELD: held[n]} for n in names if n in held}

    monkeypatch.setattr(collections, "current_auth", lambda: object())
    monkeypatch.setattr(collections.sharing, "tree", tree)
    monkeypatch.setattr(collections.sharing, "readable", readable)
    monkeypatch.setattr(collections.sharing, "roles", roles)
    monkeypatch.setattr(collections.namespaces_repo, "labels", labels)
    monkeypatch.setattr(namespaces_repo, "directory_columns", directory_columns)
    return held


async def _listed_sets() -> dict[str, list[str] | None]:
    from server.identity.api.models_collections import CollectionListInput
    from server.identity.app import collections

    out = await collections.handle_collection_list(CollectionListInput(org="o"))
    return {c.namespace: c.assistant_default_namespaces for c in out.collections}


async def test_a_collection_list_serves_each_set_by_the_callers_role(
    listed: dict[str, Any],
) -> None:
    assert await _listed_sets() == {"col-a": ["docs-restricted", "wiki"], "col-b": ["wiki"]}


async def test_a_failed_read_of_the_sets_answers_a_partial_page(listed: dict[str, Any]) -> None:
    """Fails when the list fails with the read of the sets, answers a set it did not
    read, even an empty one a client would save back over the stored set, or carries no
    note."""
    listed["error"] = ConnectionError("the registry could not be read")
    degradations.begin()
    assert await _listed_sets() == {"col-a": None, "col-b": None}
    assert "collection.list: lifecycle_unread (ConnectionError)" in degradations.current()


async def test_an_answer_reads_the_stored_set_and_none_for_a_namespace_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the answer's read could be served by a replica a save on another one has
    not reached: it reads with sequential consistency."""

    async def stored(_org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        assert sequential_reads_active()
        return {"docs": STORED} if "docs" in names else {}

    monkeypatch.setattr(namespaces_repo, "answer_defaults", stored)
    assert await answer_defaults.stored("o", "docs") == STORED
    assert await answer_defaults.stored("o", "elsewhere") == []
