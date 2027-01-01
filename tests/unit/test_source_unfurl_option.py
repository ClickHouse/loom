"""A source's unfurl option: what an update stores and refuses, the rollout gate, and the
view a source read answers. The controls store, the lease, the fleet and the caller's
roles are fakes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import machines
from server.core import hosts
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceSync,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
    UnfurlInput,
)
from server.knowledge.app import source_controls, source_unfurl, sources
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import (
    Controls,
    ControlsUnreadable,
    StoredControls,
    defaults,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.unfurl import UNFURL_MIGRATION, StoredUnfurl
from server.knowledge.store import source_controls as controls_store
from server.settings import settings

SRC = KnowledgeSource(org="acme", namespace="docs", name="wiki", kind="gdrive", source_id="s-1")


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    monkeypatch.setattr(settings, "knowledge_unfurl_links_per_item_max", 3)
    monkeypatch.setattr(settings, "knowledge_unfurl_timeout_s", 10)
    monkeypatch.setattr(settings, "knowledge_unfurl_max_chars", 10_000)


class _NotAdmin(LoomServerError):
    status_code = 403


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        call() if callable(call) else asyncio.run(call)
    return e.value


# --- the stored value ----------------------------------------------------------------------


def test_hosts_are_stored_as_a_host_list_names_them() -> None:
    value = source_unfurl.stored_value(UnfurlInput(hosts=["Docs.Example.com"], per_item=2))
    assert value == StoredUnfurl(hosts=("docs.example.com",), per_item=2).json()


def test_no_host_stores_nothing() -> None:
    assert source_unfurl.stored_value(UnfurlInput(hosts=[])) == ""


@pytest.mark.parametrize(
    ("sent", "reason"),
    [
        (["docs.example.com:8443"], "invalid_host"),
        ([".."], "invalid_host"),
        (["[2001:db8::1]"], "invalid_host"),
        (["docs.example.com", "DOCS.example.com"], "duplicate_host"),
    ],
)
def test_a_host_that_is_not_one_exact_name_is_refused(sent: list[str], reason: str) -> None:
    e = _refused(lambda: source_unfurl.stored_value(UnfurlInput(hosts=sent)))
    assert e.extra["reason"] == reason
    assert e.extra["field"].startswith("unfurl.hosts[")


def test_a_host_off_the_outbound_allowlist_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosts, "egress_check", lambda host, **kw: "not listed")
    e = _refused(lambda: source_unfurl.stored_value(UnfurlInput(hosts=["docs.example.com"])))
    assert (e.status_code, e.extra["reason"]) == (422, "host_not_allowlisted")


def test_a_limit_above_its_setting_is_refused_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_unfurl_timeout_s", 5)
    e = _refused(
        lambda: source_unfurl.stored_value(UnfurlInput(hosts=["a.example.com"], timeout_s=6))
    )
    assert e.extra["reason"] == "out_of_range"
    assert "knowledge_unfurl_timeout_s" in e.message


def test_a_key_pattern_re2_refuses_is_refused_naming_its_place() -> None:
    """Fails when the refusal does not name the pattern, so the form cannot mark it."""
    e = _refused(
        lambda: source_unfurl.stored_value(
            UnfurlInput(hosts=["a.example"], key_patterns=["/s/", "("])
        )
    )
    assert (e.status_code, e.extra["field"]) == (422, "unfurl.key_patterns[1]")
    assert "RE2" in e.message


def test_the_wire_bounds_each_list() -> None:
    with pytest.raises(PydanticValidationError):
        UnfurlInput(hosts=[f"h{i}.example.com" for i in range(21)])
    for host in ("*.example.com", "https://docs.example.com/x"):
        with pytest.raises(PydanticValidationError):
            UnfurlInput(hosts=[host])
    with pytest.raises(PydanticValidationError):
        UnfurlInput(hosts=["a.example.com"], key_patterns=["x" * 201])
    with pytest.raises(PydanticValidationError):
        UnfurlInput(hosts=["a.example.com"], per_item=21)


# --- the update ----------------------------------------------------------------------------


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """One source's controls row, the fleet's migrations, and whether the caller is admin."""
    state: dict[str, Any] = {
        "controls": StoredControls(defaults(SRC.kind, SRC.source_id), "scope"),
        "written": [],
        "fleet": UNFURL_MIGRATION,
        "admin": True,
    }

    async def stored(_src: KnowledgeSource) -> StoredControls:
        return state["controls"]

    async def write(src: KnowledgeSource, controls: Any, *, actor: str, raw_scope: Any) -> None:
        state["written"].append((controls.unfurl_json, raw_scope))
        state["controls"] = StoredControls(controls, raw_scope)

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration <= state["fleet"]

    async def admin(_org: str, _ns: str) -> None:
        if not state["admin"]:
            raise _NotAdmin("a namespace administrator is required")

    @contextlib.asynccontextmanager
    async def lease(_org: str, _ns: str) -> AsyncIterator[None]:
        yield

    async def fresh(src: KnowledgeSource, _op: str) -> KnowledgeSource:
        return src

    async def none() -> None:
        return None

    async def registration(_src: KnowledgeSource) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    monkeypatch.setattr(source_controls, "require_controls_fleet", none)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(sources, "require_source_admin", admin)
    monkeypatch.setattr(sources, "sources_lease", lease)
    monkeypatch.setattr(sources, "fresh_under_lease", fresh)
    monkeypatch.setattr(sources, "card_update_registration", registration)
    return state


def _update(src: KnowledgeSource = SRC, **kw: Any) -> KnowledgeSourceUpdateOutput:
    body = KnowledgeSourceUpdateInput(org=src.org, namespace=src.namespace, name=src.name, **kw)
    return asyncio.run(source_unfurl.update(src, body))


def test_an_update_stores_the_option_with_the_other_controls_carried(
    store: dict[str, Any],
) -> None:
    out = _update(unfurl=UnfurlInput(hosts=["docs.example.com"]))
    assert out.name == "wiki"
    assert store["written"] == [(StoredUnfurl(hosts=("docs.example.com",)).json(), "scope")]


def test_an_update_to_the_value_held_writes_nothing(store: dict[str, Any]) -> None:
    _update(unfurl=UnfurlInput(hosts=["docs.example.com"]))
    _update(unfurl=UnfurlInput(hosts=["docs.example.com"]))
    assert len(store["written"]) == 1
    _update(unfurl=UnfurlInput(hosts=[]))
    assert store["written"][-1][0] == ""


def test_the_option_is_sent_alone(store: dict[str, Any]) -> None:
    e = _refused(
        lambda: _update(unfurl=UnfurlInput(hosts=["docs.example.com"]), mine_decisions=False)
    )
    assert e.extra["reason"] == "unfurl_alone"
    assert store["written"] == []


def test_only_a_namespace_admin_sets_the_option(store: dict[str, Any]) -> None:
    store["admin"] = False
    assert _refused(lambda: _update(unfurl=UnfurlInput(hosts=["a.example.com"]))).status_code == 403
    assert store["written"] == []


@pytest.mark.parametrize(
    "changes",
    [
        {"access": domain.MIRRORED_ACCESS},
        {"credential_mode": "connected"},
        {"kind": "mcp", "credential_mode": "worker"},
    ],
    ids=["mirrored", "connected", "worker_registration"],
)
def test_a_source_whose_writer_does_not_unfurl_takes_no_option(
    store: dict[str, Any], changes: dict[str, Any]
) -> None:
    src = dataclasses.replace(SRC, **changes)
    e = _refused(lambda: _update(src, unfurl=UnfurlInput(hosts=["a.example.com"])))
    assert e.extra["reason"] == "not_governable"
    assert "assigned to a worker subject whatever its access" in e.message
    assert store["written"] == []


@pytest.mark.parametrize("access", [domain.NAMESPACE_ACCESS, domain.MIRRORED_ACCESS])
def test_a_source_assigned_to_a_worker_subject_takes_the_option_whatever_its_access(
    store: dict[str, Any], access: str
) -> None:
    """Fails when an assigned source whose copies live in the namespace's mirror is
    refused: its puts unfurl as a namespace assignment's do."""
    assigned = dataclasses.replace(
        SRC, kind="mcp", credential_mode="worker", access=access, worker_subject="sa:acme:bot"
    )
    _update(assigned, unfurl=UnfurlInput(hosts=["a.example.com"]))
    assert store["written"] == [(StoredUnfurl(hosts=("a.example.com",)).json(), "scope")]


def test_the_option_waits_until_every_replica_runs_its_migration(store: dict[str, Any]) -> None:
    store["fleet"] = UNFURL_MIGRATION - 1
    e = _refused(lambda: _update(unfurl=UnfurlInput(hosts=["a.example.com"])))
    assert (e.status_code, e.extra["reason"]) == (503, "rollout_incomplete")
    assert store["written"] == []


def test_the_view_shows_each_limit_in_force_and_the_stored_option_to_an_admin() -> None:
    raw = StoredUnfurl(hosts=("a.example.com",), per_item=9, key_patterns=("/s/",)).json()
    view = source_unfurl.view_of(raw, admin=True)
    assert view is not None
    assert (view.hosts, view.per_item, view.timeout_s, view.max_chars) == (
        ["a.example.com"],
        3,
        10,
        10_000,
    )
    assert view.key_pattern_count == 1 and view.active and view.readable
    assert view.stored is not None and view.stored.per_item == 9
    assert view.stored.key_patterns == ["/s/"]
    reader = source_unfurl.view_of(raw, admin=False)
    assert reader is not None and reader.stored is None


def test_a_per_item_limit_of_zero_shows_the_option_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_unfurl_links_per_item_max", 0)
    view = source_unfurl.view_of(StoredUnfurl(hosts=("a.example.com",)).json(), admin=False)
    assert view is not None and not view.active and view.per_item == 0


def test_an_unreadable_option_reads_unreadable() -> None:
    view = source_unfurl.view_of('{"v": 9}', admin=True)
    assert view is not None and not view.readable and not view.active and view.hosts == []
    assert view.stored is None and view.limits.timeout_s == view.timeout_s == 10
    assert source_unfurl.view_of("", admin=True) is None


def test_unreadable_controls_read_unreadable_and_no_option_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(_src: KnowledgeSource) -> StoredControls:
        raise ControlsUnreadable("no")

    async def admin() -> bool:
        raise AssertionError("asked only for a stored option")

    monkeypatch.setattr(source_controls, "stored_controls", broken)
    view = asyncio.run(source_unfurl.view(SRC, admin))
    assert view is not None and not view.readable

    async def empty(_src: KnowledgeSource) -> StoredControls:
        return StoredControls(defaults(SRC.kind, SRC.source_id), "")

    monkeypatch.setattr(source_controls, "stored_controls", empty)
    assert asyncio.run(source_unfurl.view(SRC, admin)) is None


def test_a_served_source_reads_its_option_from_its_governance_views_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the view of a served source reads its controls again for the option the
    governance view's read already holds, or shows an option its governance view could
    not read."""

    async def unread(_src: KnowledgeSource) -> StoredControls:
        raise AssertionError("the governance view's read holds the option")

    async def admin() -> bool:
        return True

    monkeypatch.setattr(source_controls, "stored_controls", unread)
    raw = StoredUnfurl(hosts=("a.example.com",)).json()
    controls = Controls(SRC.source_id, unfurl_json=raw)
    row = controls_store.controls_row(SRC, controls, "", actor="human:ada", version=1)
    governed = source_controls._view(
        SRC, row, [], None, 0, "", admin=True, counted=True, check=None
    )
    assert governed.unfurl_json == raw
    view = asyncio.run(source_unfurl.view(SRC, admin, governed))
    assert view is not None and view.hosts == ["a.example.com"] and view.stored is not None
    shown = asyncio.run(
        source_unfurl.view(SRC, admin, source_controls._unread_view(SRC, counted=True))
    )
    assert shown is not None and not shown.readable


def test_a_sync_state_shows_its_unfurl_counts_and_drops_any_other_value() -> None:
    shown = domain.sync_of_state({"status": "ok", "unfurl": {"fetched": 2, "failed": 0, "x": -1}})
    assert shown["unfurl"] == {"fetched": 2}
    assert "unfurl" not in domain.sync_of_state({"status": "ok", "unfurl": "many"})
    assert "unfurl" not in KnowledgeSourceSync(status="ok").model_dump()
    assert KnowledgeSourceSync(status="ok", unfurl={"fetched": 1}).model_dump()["unfurl"] == {
        "fetched": 1
    }
