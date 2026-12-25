"""A namespace's default answer set: stored as its admin wrote it (stripped, without
repeats or the namespace itself, bounded with the home by `assistant_max_namespaces`), a
change waits for every live replica to keep the column while a resend of the stored set
waits for nothing, and a reader who does not administer the namespace is served only the
members they reach."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import answer_defaults, namespace_lifecycle
from server.identity.app import namespace as h
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

NOW = datetime(2026, 9, 28, 12, 0, 0)
STORED = ["docs-public", "docs-restricted"]
# What a registry row needs besides the set for `registry_row` to rebuild it.
ROW = {"tags": [], "conversation_logging_enabled": False}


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
    assert answer_defaults.sent(inp, "docs") == STORED
    with pytest.raises(ValidationError):
        answer_defaults.sent(
            inp.model_copy(update={"assistant_default_namespaces": [*STORED, "x"]}), "docs"
        )
    assert (
        answer_defaults.sent(inp.model_copy(update={"assistant_default_namespaces": None}), "docs")
        is None
    )


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The live fleet's heartbeats, read through `machines.fleet_at`: every replica at the
    migration unless `fleet[0]` is 0, unreadable when it is -1. Returns the reads, after
    the state entry."""
    from server.core import instances

    state = [ANSWER_DEFAULTS_MIGRATION]

    async def read_live(_ch: Any, **_: Any) -> list[dict[str, Any]]:
        state.append(state[0])
        if state[0] < 0:
            raise ConnectionError("heartbeats unreadable")
        return [{"schema_version": state[0]}]

    monkeypatch.setattr(instances, "read_live", read_live)
    return state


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
    assert answer_defaults.sent(inp, "col-docs") == ["wiki"]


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


async def test_an_answer_reads_the_stored_set_and_none_for_a_namespace_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stored(_org: str, names: list[str], **_: Any) -> dict[str, list[str]]:
        return {"docs": STORED} if "docs" in names else {}

    monkeypatch.setattr(namespaces_repo, "answer_defaults", stored)
    assert await answer_defaults.stored("o", "docs") == STORED
    assert await answer_defaults.stored("o", "elsewhere") == []
