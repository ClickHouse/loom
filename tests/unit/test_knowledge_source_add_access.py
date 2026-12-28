"""A shared source's `access` on add (server/knowledge/app/sources.py): a kind whose
release proves it keeps each item's permission list may be added per item, once every
live process reads a list's origin; any other kind is refused before any store request, a
connected or crawl source takes only mirrored, and an update keeps what the add chose.

A defect these fail on: a shared tracker or chat source stored mirrored with no proof its
lists are kept, a per-item add stored while an older build would keep it for every reader
of the namespace, a per-item add taken with mirrored sources off or without sign-in or
whose account sees no permission list, an add stored otherwise than its `access` asked or
audited without it, an update that switches who reads a source's copies, and a refusal of
a per-item source's check, rotate, sync or item change that promises an upgrade.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_probes
from server.knowledge.app import sources as app
from server.knowledge.domain import access_list
from server.knowledge.domain import sources as domain
from server.settings import settings
from tests.unit.test_knowledge_sources import NS, ORG, SECRET, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)
KEY = (ORG, NS, "design-decks")


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The fleet reads a call makes; every live process runs `at` and the ones below it."""
    state: dict[str, Any] = {"at": access_list.LIST_ORIGIN_MIGRATION, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


@pytest.fixture
def per_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mirrored sources on and sign-in required, as a per-item add needs."""
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def test_a_drive_source_added_per_item_is_kept_in_the_mirror(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(access="mirrored")))
    src = fake.rows[KEY]
    assert src.access == domain.MIRRORED_ACCESS and domain.mirror_synced(src)
    assert out.access_rule is not None
    assert out.access_rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
    assert access_list.LIST_ORIGIN_MIGRATION in fleet["asked"]


@pytest.mark.parametrize("access", [None, "namespace"])
def test_a_drive_source_added_without_per_item_access_is_read_by_the_namespace(
    fake: _Store, fleet: dict[str, Any], access: str | None
) -> None:
    """Fails when an add that does not ask for per-item access is stored mirrored, or
    waits for the build that reads a list's origin."""
    asyncio.run(app.handle_knowledge_source_add(_add(access=access)))
    assert fake.rows[KEY].access == domain.NAMESPACE_ACCESS
    assert access_list.LIST_ORIGIN_MIGRATION not in fleet["asked"]


def test_a_per_item_add_waits_for_every_process_and_its_dry_run_does_not(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    """Fails when a per-item add is stored while an older build, which reads no `access`
    on add, would keep the source for every reader of the namespace."""
    fleet["at"] = access_list.LIST_ORIGIN_MIGRATION - 1
    refused = _refusal(app.handle_knowledge_source_add(_add(access="mirrored")))
    assert (refused["code"], refused["reason"], refused["retry_after_s"]) == ROLLOUT
    assert fake.rows == {} and fake.probes == []
    out = asyncio.run(app.handle_knowledge_source_add(_add(access="mirrored", dry_run=True)))
    assert out.dry_run and fake.rows == {}
    assert out.access_rule is not None
    assert out.access_rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED


def test_a_kind_whose_release_does_not_prove_its_lists_is_refused_per_item(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    """Fails when a shared tracker source is stored mirrored though no release proves it
    keeps each issue's permission list, the refusal waits for a probe, or it does not name
    the option that keeps private teams' copies for their members."""
    sent = _add(
        name="tracker",
        kind="linear",
        config=None,
        items=[{"type": "workspace"}],
        credential="lin_api_unit-test-key",
        access="mirrored",
    )
    refused = _refusal(app.handle_knowledge_source_add(sent))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "capability_missing")
    assert "linear" in refused["message"]
    assert "kind_options.private_teams.access to members" in refused["message"]
    assert fake.rows == {} and fake.probes == []
    page_store = _add(
        name="pages",
        kind="notion",
        config=None,
        items=[{"type": "page", "id": "0123456789abcdef0123456789abcdef"}],
        credential="ntn_unit-test-key",
        access="mirrored",
    )
    refused = _refusal(app.handle_knowledge_source_add(page_store))
    assert refused["reason"] == "capability_missing"
    assert "kind_options" not in refused["message"]
    meetings = _add(
        name="calls",
        kind="recording",
        config={"provider": "zoom", "ids": ["123456789"]},
        access="mirrored",
    )
    refused = _refusal(app.handle_knowledge_source_add(meetings))
    assert refused["reason"] == "capability_missing"
    assert "config.audience to participants" in refused["message"]
    assert domain.mirror_capable("gdrive")
    for kind in ("linear", "slack", "notion", "recording", "github"):
        assert not domain.mirror_capable(kind), kind


@pytest.mark.parametrize(
    ("switch", "signed_in"), [(False, True), (True, False)], ids=["switch-off", "auth-off"]
)
def test_a_per_item_add_needs_mirrored_sources_and_sign_in(
    fake: _Store,
    fleet: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    switch: bool,
    signed_in: bool,
) -> None:
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: signed_in)
    refused = _refusal(app.handle_knowledge_source_add(_add(access="mirrored")))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "mirrored_sources_off")
    assert fake.rows == {} and fake.probes == []


def _tracker_of_members(access: str | None, **kw: Any) -> Any:
    """A tracker add whose private teams are read by their members, sending `access`."""
    return _add(
        name="tracker",
        kind="linear",
        config=None,
        items=[{"type": "team", "id": "4f6a2c1e-8b3d-4e5f-9a7b-1c2d3e4f5a6b"}],
        credential="lin_api_unit-test-key",
        kind_options={"private_teams": {"access": "members"}},
        access=access,
        **kw,
    )


def test_an_add_whose_options_keep_copies_for_members_refuses_namespace_access(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    """Fails when an add that sends `access: namespace` is stored mirrored because its
    private-team option reads members, the answer contradicting the request, or when the
    refusal waits for a probe."""
    refused = _refusal(app.handle_knowledge_source_add(_tracker_of_members("namespace")))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "access")
    assert fake.rows == {} and fake.probes == []


@pytest.mark.parametrize("access", [None, "mirrored"])
def test_an_add_whose_options_keep_copies_for_members_takes_agreeing_access(
    fake: _Store, fleet: dict[str, Any], per_item: None, access: str | None
) -> None:
    """Fails when `access: mirrored`, which the private-team option already gives, is
    refused as a kind without proven lists, or waits for the build that reads a list's
    origin."""
    asyncio.run(app.handle_knowledge_source_add(_tracker_of_members(access)))
    assert fake.rows[(ORG, NS, "tracker")].access == domain.MIRRORED_ACCESS
    assert access_list.LIST_ORIGIN_MIGRATION not in fleet["asked"]


def test_a_per_item_drive_probe_reads_a_permission_list(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    """Fails when a per-item Drive add does not ask its probe for a file's permission list,
    or an add read by the namespace does."""
    asyncio.run(app.handle_knowledge_source_add(_add(access="mirrored", dry_run=True)))
    asyncio.run(app.handle_knowledge_source_add(_add(dry_run=True)))
    asked = [config.get(source_probes.GDRIVE_PERMISSIONS) for _, config, _ in fake.probes]
    assert asked == [True, None]


def test_a_per_item_drive_add_whose_account_sees_no_permission_list_is_refused(
    fake: _Store, fleet: dict[str, Any], per_item: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a per-item Drive source is stored though the store tells its account
    nobody's permissions, so every copy would be read by no one."""

    async def _unread(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        return source_probes.Probe(documents=3, permissions_unread=True)

    monkeypatch.setattr(source_probes, "probe", _unread)
    refused = _refusal(app.handle_knowledge_source_add(_add(access="mirrored")))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "permissions_unread")
    assert "Editor" in refused["message"]
    assert fake.rows == {}


@pytest.mark.parametrize("mode", ["connected", "crawl"])
def test_a_connected_or_crawl_source_takes_no_namespace_access(
    fake: _Store, fleet: dict[str, Any], mode: str
) -> None:
    """Fails when a connected or crawl source, whose copies are always read per item, is
    taken with `access: namespace` as if every reader of the namespace read them, or the
    refusal waits for its mode's own add."""
    sent = _add(credential_mode=mode, access="namespace")
    refused = _refusal(app.handle_knowledge_source_add(sent))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "access")
    assert fake.rows == {} and fake.probes == []


def test_a_per_item_source_takes_no_repository_tag(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    refused = _refusal(app.handle_knowledge_source_add(_add(access="mirrored", repo="acme/app")))
    assert refused["code"] == "BAD_CONFIG" and "repo" in refused["message"]
    assert fake.rows == {}


@pytest.mark.parametrize("access", [None, "mirrored"])
def test_an_add_whose_options_keep_copies_for_members_takes_no_repository_tag(
    fake: _Store, fleet: dict[str, Any], per_item: None, access: str | None
) -> None:
    """Fails when an add stored mirrored by its options keeps a repository tag its copies
    never carry, or answers otherwise with `access: mirrored` than without it."""
    refused = _refusal(
        app.handle_knowledge_source_add(_tracker_of_members(access, repo="acme/app"))
    )
    assert refused["code"] == "BAD_CONFIG" and "repo" in refused["message"]
    assert fake.rows == {} and fake.probes == []


@pytest.mark.parametrize(
    ("kw", "stored"),
    [
        ({"access": "mirrored"}, domain.MIRRORED_ACCESS),
        ({}, domain.NAMESPACE_ACCESS),
    ],
    ids=["per-item", "namespace"],
)
def test_the_add_audit_row_records_who_reads_the_copies(
    fake: _Store, fleet: dict[str, Any], per_item: None, kw: dict[str, Any], stored: str
) -> None:
    """Fails when the audit row of a shared add does not say whether every reader of the
    namespace reads its copies, or says otherwise than the source stored."""
    sent = _add(**kw)
    out = asyncio.run(app.handle_knowledge_source_add(sent))
    assert app.source_add_audit_subject(sent, out.model_dump())["access"] == stored
    assert fake.rows[KEY].access == stored
    members = _tracker_of_members(None)
    out = asyncio.run(app.handle_knowledge_source_add(members))
    subject = app.source_add_audit_subject(members, out.model_dump())
    assert subject["access"] == domain.MIRRORED_ACCESS


@pytest.mark.parametrize(
    "call",
    [
        lambda: app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
        ),
        lambda: app.handle_knowledge_source_rotate(
            KnowledgeSourceRotateInput(
                org=ORG, namespace=NS, name="design-decks", credential=SECRET
            )
        ),
        lambda: app.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
        ),
        lambda: app.handle_knowledge_source_update(
            KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", include=["pdf"])
        ),
    ],
    ids=["check", "rotate", "sync_now", "update"],
)
def test_a_per_item_source_is_changed_only_by_a_new_add(
    fake: _Store, fleet: dict[str, Any], per_item: None, call: Any
) -> None:
    """Fails when an op this build does not serve for a source read per item promises an
    upgrade that serves it, or does not name the removal and the new add, under another
    name since the removed source keeps its own, that change it."""
    asyncio.run(app.handle_knowledge_source_add(_add(access="mirrored")))
    refused = _refusal(call())
    assert refused["code"] == "SOURCE_NOT_SERVED"
    assert "remove it with its documents" in refused["message"]
    assert "another name" in refused["message"] and "upgrade" not in refused["message"]


def test_a_per_item_source_is_paused_by_an_update(
    fake: _Store, fleet: dict[str, Any], per_item: None
) -> None:
    """Fails when a source read per item cannot be paused, which is how its turns stop."""
    asyncio.run(app.handle_knowledge_source_add(_add(access="mirrored")))
    update = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", paused=True)
    asyncio.run(app.handle_knowledge_source_update(update))
    assert fake.rows[KEY].paused


def test_an_update_takes_no_access() -> None:
    """Fails when an update may switch who reads a source's copies: the add's choice holds
    for the source's life, and a sent `access` is named in `ignored_args`."""
    assert "access" not in KnowledgeSourceUpdateInput.model_fields
    assert "access" in KnowledgeSourceAddInput.model_fields
    with pytest.raises(ValueError):
        _add(access="members")
