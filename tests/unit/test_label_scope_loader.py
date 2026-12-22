"""The loader of the label scope (`namespace_labels.request_scope`): which lapsed entries a
caller holds, the fail-closed summary, and the per-request memo."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.auth.context import current_auth_var, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import grant_cache, label_scope
from server.core.label_scope import GrantFacts, LabelScope, Removal
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
ERASED = Removal("t", "r", 3, "default_label")  # `r` was erased since: incarnation 5
LAPSED = Removal("t", "s", 0, "default_label")  # `t`'s default label left `s`
STANDING = Removal("t", "q", 0, "default_label")  # `t`'s default label still holds `q`


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("t", "r", "s", "q"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_current_auth(_caller())
    grant_cache.clear()

    async def facts(org: str, target: str, names: Any) -> GrantFacts:
        return GrantFacts(
            target=target, default_label=frozenset({"q"}), incarnations={"r": 5, "s": 0, "q": 0}
        )

    monkeypatch.setattr(namespace_labels, "grant_facts", facts)
    yield
    set_current_auth(None)
    grant_cache.clear()


def _removals(monkeypatch: pytest.MonkeyPatch, *entries: Removal) -> list[str]:
    loads: list[str] = []

    async def load(org: str) -> tuple[Removal, ...]:
        loads.append(org)
        return entries

    monkeypatch.setattr(namespace_labels, "_load_removals", load)
    return loads


def _reach(monkeypatch: pytest.MonkeyPatch, answers: dict[str, bool | None]) -> None:
    async def row_reach(org: str, namespace: str) -> bool | None:
        return answers.get(namespace, False)

    monkeypatch.setattr(authz, "row_reach", row_reach)


async def test_an_entry_of_an_erased_incarnation_is_unheld_by_a_caller_who_holds_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller the gate admits to `r` holds an entry written under an
    incarnation of `r` erased since: the rows it names were not written for the
    namespace the caller reads now."""
    _removals(monkeypatch, ERASED, STANDING)
    _reach(monkeypatch, {"r": True})
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope == LabelScope(targets=("t",), unheld={"t": (ERASED.entry,)})


async def test_a_lapsed_entry_is_held_only_where_the_gate_says_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a lapsed entry is held by a caller the gate refuses, or could not
    verify (`row_reach` None), or is left out for a caller the gate admits."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {"s": None})
    assert (await namespace_labels.request_scope(ORG, ("t",))).unheld == {"t": (LAPSED.entry,)}
    set_current_auth(_caller())  # a new request
    _reach(monkeypatch, {"s": True})
    assert (await namespace_labels.request_scope(ORG, ("t",))).unheld == {}


async def test_a_failed_summary_read_hides_every_row_that_carries_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose read of the removals failed reads anything but the
    fail-closed scope."""

    async def down(org: str) -> tuple[Removal, ...]:
        raise ConnectionError("the read failed")

    monkeypatch.setattr(namespace_labels, "_load_removals", down)
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope == LabelScope(targets=("t",), summary_unread=True)
    assert "empty(reach_removed)" in label_scope.namespaces_sql(scope, {})


@pytest.mark.label_state
async def test_an_org_past_the_bound_hides_every_row_that_carries_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org holding more removal entries than `label_removals_max` is read
    as if the ones past the bound did not exist, or the read is not one bounded,
    decision-consistent statement."""
    monkeypatch.setattr(settings, "label_removals_max", 100)
    row = {
        "namespace": "t",
        "removed_namespace": "r",
        "incarnation": 0,
        "rule": "public",
        "est_rows": 1,
        "cleared": 0,
    }
    ch = RecordingCH().on("FROM loom.label_removals", [row] * 101)
    ch.install(monkeypatch)
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope.summary_unread
    (read,) = ch.statements(kind="query_all")
    assert "FINAL" in read.sql and read.params == {"org": ORG, "cap": 101}


async def test_one_request_reads_one_scope_per_set_of_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the memo is keyed by anything but (org, targets), when two orgs share
    an entry, or when binding a principal, through `set_current_auth` or not, keeps the
    last principal's scopes."""
    loads = _removals(monkeypatch, LAPSED)
    calls: list[str] = []

    async def row_reach(org: str, namespace: str) -> bool:
        calls.append(f"{org}/{namespace}")
        return False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    first = await namespace_labels.request_scope(ORG, ("t",))
    assert await namespace_labels.request_scope(ORG, ("t",)) is first
    assert await namespace_labels.request_scope(ORG, ("t", "u")) is not first
    other = await namespace_labels.request_scope("globex", ("t",))
    assert other is not first
    assert calls == ["acme/s", "acme/s", "globex/s"]
    assert loads == ["acme", "globex"]  # the summary is cached per org
    set_current_auth(_caller())
    again = await namespace_labels.request_scope(ORG, ("t",))
    assert again is not first
    current_auth_var.set(_caller())
    assert await namespace_labels.request_scope(ORG, ("t",)) is not again


async def test_a_request_with_no_caller_reads_the_plain_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker or an auth-off request reads the removals: it has no reader
    to hide a row from."""
    loads = _removals(monkeypatch, LAPSED)
    set_current_auth(None)
    assert await namespace_labels.request_scope(ORG, ("t",)) == LabelScope(targets=("t",))
    assert loads == []


async def test_boot_installs_the_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the installed loader is not `request_scope`, so a served read would
    take the plain filter."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {})
    namespace_labels.install()
    assert label_scope.installed() and label_scope.readiness_check().ok
    params: dict[str, Any] = {}
    sql = await label_scope.where(params, org=ORG, targets=["t"])
    assert "hasAny(reach_removed" in sql and params["ls_u0"] == [LAPSED.entry]
