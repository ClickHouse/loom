# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A new source's decision mining default on the test's own ClickHouse, through the real
HTTP router in this process (`tests/integration/_archived.py`), the add's probe answered
in-process.

Two adds of one kind under the deployment's list of default origins: the one whose
origin is not listed is stored off and the one whose origin is listed on, each answer
naming the default in `applied` with the setting, and `list` and `inspect` saying why
the switch holds; a switch sent with the add other than its origin's default is stored
as sent, set by an admin (`loom knowledge source add --mining` sends
`mine_decisions: true`, on for an origin not listed), and an update of a default reads
as set by an admin. A rolling Drive source added while its origin is listed stores
mining off, its answer naming the rolling default with no setting and `inspect` its
rolling reason and flag, until an admin's update turns it on. A source stored before the
reason was kept reads its switch with no reason. The assignment that makes a worker source takes the default for its origin, and
a later assignment that sends no switch keeps the stored one. An update of the budget
alone (the body `--mining-budget 50` sends) keeps the stored selection and exclusions.
A source kept in the mirror reads its switch from its controls alone: off until an admin
turns it on, whatever its registration row holds.

A defect these fail on: a default read from the wrong origin, a listed origin that
turns a rolling source on, a reason dropped by the controls write, a later assignment that writes the default again over an admin's switch,
a stored source whose switch the setting changes, a budget update that replaces the
selection, or a mirrored source shown a switch.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.integration._archived import post, served  # noqa: F401 — fixture reuse
from tests.integration._resources import seed_namespaces, unique_org
from tests.integration._sources import CONFIG, put_source

SETTING = "knowledge_mine_decisions_default_origins"
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32
# A terms attestation: the Drive source is not rolling, so it may mine.
ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}


def _default(out: dict[str, Any]) -> list[tuple[Any, ...]]:
    """The answer's `applied` entries for the switch, as (served, setting, reason)."""
    return [
        (a["served"], a.get("setting"), a["reason"])
        for a in out.get("applied") or ()
        if a["field"] == "mine_decisions"
    ]


async def _place(served: Any, mint_test_token: Any) -> tuple[str, str, str]:
    """A registered namespace of a new org and an admin token for it."""
    org, ns = unique_org("mining-default"), f"team-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    r = await post(
        served,
        admin,
        "namespace.register",
        {"org": org, "namespace": ns, "owner_email": "owner@example.com"},
    )
    assert r.status_code == 200, r.text[:300]
    return org, ns, admin


@pytest.mark.asyncio
async def test_two_adds_take_their_origin_s_default_and_list_and_inspect_say_why(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_probes
    from server.settings import settings

    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    org, ns, admin = await _place(served, mint_test_token)
    at = {"org": org, "namespace": ns}

    async def add(name: str, **extra: Any) -> dict[str, Any]:
        body = {
            **at,
            "name": name,
            "kind": "notion",
            "items": [{"type": "page", "id": uuid.uuid4().hex}],
            "credential": "read-only-source-credential",
            # Its path: a service token's acknowledgement stores it due.
            "collection_wide_ack": "0" * 64,
            **extra,
        }
        r = await post(served, admin, "knowledge.source.add", body)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    monkeypatch.setattr(settings, SETTING, "")
    off = await add("notes-off")
    assert _default(off) == [(False, SETTING, "default")]
    assert off["mining_origin"] == "document"
    # A switch sent for an origin the deployment does not list is stored as sent.
    forced = await add("notes-forced", mine_decisions=True)
    assert _default(forced) == []
    monkeypatch.setattr(settings, SETTING, "document")
    on = await add("notes-on")
    assert _default(on) == [(True, SETTING, "default")]
    sent = await add("notes-sent", mine_decisions=False)
    assert _default(sent) == []

    listed = await post(served, admin, "knowledge.source.list", at)
    assert listed.status_code == 200, listed.text[:300]
    views = {s["name"]: s["mining"] for s in listed.json()["sources"]}
    assert {n: (v["mine_decisions"], v["default_reason"]) for n, v in views.items()} == {
        "notes-off": (False, "origin_not_listed"),
        "notes-forced": (True, "set_by_admin"),
        "notes-on": (True, "origin_listed"),
        "notes-sent": (False, "set_by_admin"),
    }
    inspected = await post(served, admin, "knowledge.source.inspect", {**at, "name": "notes-on"})
    assert inspected.status_code == 200, inspected.text[:300]
    assert inspected.json()["mining"] == views["notes-on"]
    assert views["notes-on"]["origin"] == "document"

    # An admin's switch over a default reads as theirs; the setting changes no stored source.
    r = await post(
        served,
        admin,
        "knowledge.source.update",
        {**at, "name": "notes-off", "mine_decisions": True},
    )
    assert r.status_code == 200, r.text[:300]
    monkeypatch.setattr(settings, SETTING, "")
    after = await post(served, admin, "knowledge.source.inspect", {**at, "name": "notes-off"})
    assert (after.json()["mining"]["mine_decisions"], after.json()["mining"]["default_reason"]) == (
        True,
        "set_by_admin",
    )
    still = await post(served, admin, "knowledge.source.inspect", {**at, "name": "notes-on"})
    assert still.json()["mining"]["mine_decisions"] is True


@pytest.mark.asyncio
async def test_a_rolling_add_defaults_off_despite_a_listed_origin_and_an_admin_turns_it_on(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_probes
    from server.settings import settings

    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    monkeypatch.setattr(settings, SETTING, "document")
    org, ns, admin = await _place(served, mint_test_token)
    at = {"org": org, "namespace": ns}
    add = {**at, "name": "decks", "kind": "gdrive", "config": CONFIG, "credential": "{}"}
    r = await post(served, admin, "knowledge.source.add", add)
    assert r.status_code == 200, r.text[:300]
    assert _default(r.json()) == [(False, None, "rolling")]
    assert r.json()["mining_origin"] == "document"

    async def view() -> tuple[Any, ...]:
        r = await post(served, admin, "knowledge.source.inspect", {**at, "name": "decks"})
        assert r.status_code == 200, r.text[:300]
        shown = r.json()["mining"]
        return shown["mine_decisions"], shown["default_reason"], shown.get("rolling", False)

    assert await view() == (False, "rolling", True)
    r = await post(
        served, admin, "knowledge.source.update", {**at, "name": "decks", "mine_decisions": True}
    )
    assert r.status_code == 200, r.text[:300]
    assert await view() == (True, "set_by_admin", True)


@pytest.mark.asyncio
async def test_a_source_stored_before_the_reason_was_kept_keeps_its_switch(
    served: Any, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, SETTING, "")
    org, ns, admin = await _place(served, mint_test_token)
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": "design-decks",
            "source_id": str(uuid.uuid4()),
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "options_json": json.dumps({"kind_options": ATTESTED}),
            "credential_enc": "not-a-sealed-value",
            "created_by": "alice",
            "active": True,
        },
    )
    r = await post(
        served,
        admin,
        "knowledge.source.inspect",
        {"org": org, "namespace": ns, "name": "design-decks"},
    )
    assert r.status_code == 200, r.text[:300]
    view = r.json()["mining"]
    assert (view["mine_decisions"], view["default_reason"], view["origin"]) == (
        True,
        "",
        "document",
    )


@pytest.mark.asyncio
async def test_the_assignment_that_makes_a_source_takes_its_default_and_a_later_one_keeps_it(
    served: Any,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    org = worker_source_org(unique_org("mining-assigned"))
    # The agent's home as its first exchange leaves it: the directory row and its grant.
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    at = {"org": org, "namespace": HOME}

    def assignment(name: str, generation: int = 1, **extra: Any) -> dict[str, Any]:
        return {
            **at,
            "name": name,
            "worker_subject": WORKER,
            "upstream_rights": "none",
            "reader": "pages",
            "ref": f"{name}-1",
            "generation": generation,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}],
            **extra,
        }

    async def assign(body: dict[str, Any]) -> dict[str, Any]:
        r = await post(served, host, "knowledge.source.worker_assign", body)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    async def view(name: str) -> dict[str, Any]:
        r = await post(served, host, "knowledge.source.inspect", {**at, "name": name})
        assert r.status_code == 200, r.text[:300]
        return dict(r.json()["mining"])

    monkeypatch.setattr(settings, SETTING, "")
    made = await assign(assignment("notes"))
    assert made["created"] is True and made["mining_origin"] == "document"
    assert _default(made) == [(False, SETTING, "default")]
    assert ((await view("notes"))["mine_decisions"], (await view("notes"))["default_reason"]) == (
        False,
        "origin_not_listed",
    )
    monkeypatch.setattr(settings, SETTING, "document")
    listed = await assign(assignment("pages"))
    assert _default(listed) == [(True, SETTING, "default")]
    assert (await view("pages"))["default_reason"] == "origin_listed"

    # A later call with no switch keeps the stored one and names no default.
    again = await assign(assignment("notes", generation=2))
    assert again["created"] is False and _default(again) == []
    assert (await view("notes"))["mine_decisions"] is False
    # One that sends it stores it.
    await assign(assignment("notes", generation=3, mine_decisions=True))
    shown = await view("notes")
    assert (shown["mine_decisions"], shown["default_reason"]) == (True, "set_by_admin")


@pytest.mark.asyncio
async def test_an_update_of_the_budget_alone_keeps_the_stored_selection_and_exclusions(
    served: Any, mint_test_token: Any
) -> None:
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    org, ns, admin = await _place(served, mint_test_token)
    at = {"org": org, "namespace": ns, "name": "roadmap"}
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name="roadmap",
            kind="linear",
            source_id=str(uuid.uuid4()),
            items=[{"type": "project", "id": str(uuid.uuid4())}],
            created_by="alice",
        )
    )
    chosen = {
        "select": {"projects": ["Alpha"]},
        "exclude": [{"facet": "label", "values": ["wip"]}],
    }
    r = await post(served, admin, "knowledge.source.update", {**at, "mining": chosen})
    assert r.status_code == 200, r.text[:300]
    # What `loom knowledge source update --mining-budget 50` sends.
    budget = {"mining": {"daily_budget_usd": 50.0}}
    r = await post(served, admin, "knowledge.source.update", {**at, **budget})
    assert r.status_code == 200, r.text[:300]
    inspected = await post(served, admin, "knowledge.source.inspect", at)
    assert inspected.status_code == 200, inspected.text[:300]
    view = inspected.json()["mining"]
    assert view["select"] == [{"field": "projects", "values": [{"id": "Alpha", "name": ""}]}]
    assert view["exclude"] == [{"facet": "label", "values": ["wip"]}]
    assert (view["daily_budget_usd"], view["daily_budget_default"]) == (50.0, False)


@pytest.mark.asyncio
async def test_a_source_kept_in_the_mirror_reads_off_whatever_its_row_holds(
    served: Any, mint_test_token: Any
) -> None:
    """A tracker source whose private teams are kept for their members, mirrored, whose
    registration row holds the switch on as every one added before it could mine does:
    it may mine, so its view names no reason it is not, and its switch, read from its
    controls alone, is off."""
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources

    org, ns, admin = await _place(served, mint_test_token)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name="private-teams",
            kind="linear",
            source_id=str(uuid.uuid4()),
            items=[{"type": "team", "id": str(uuid.uuid4())}],
            kind_options={"private_teams": {"access": "members"}},
            mine_decisions=True,
            access=MIRRORED_ACCESS,
            created_by="alice",
        )
    )
    at = {"org": org, "namespace": ns}
    listed = await post(served, admin, "knowledge.source.list", at)
    assert listed.status_code == 200, listed.text[:300]
    [entry] = listed.json()["sources"]
    assert entry["mine_decisions"] is False
    inspected = await post(
        served, admin, "knowledge.source.inspect", {**at, "name": "private-teams"}
    )
    assert inspected.status_code == 200, inspected.text[:300]
    for view in (entry["mining"], inspected.json()["mining"]):
        assert "not_mined" not in view
        assert (view["mine_decisions"], view["default_reason"]) == (False, "")
