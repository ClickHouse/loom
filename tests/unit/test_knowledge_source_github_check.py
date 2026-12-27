"""The checklist of a `github` source's probe: one line for each step it ran, in order,
on a dry run, an add and a check, and the lines reached so far on every refusal, over the
registry and GitHub API of test_knowledge_source_github. No line holds the App's key.
Every repository is made up here."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.knowledge.api.models_sources import KnowledgeSourceCheckInput
from server.knowledge.app import catalog_admin
from server.knowledge.app import sources as app
from tests.unit.github_issues_fake import INSTALLATION, FakeGitHub, credential
from tests.unit.test_knowledge_source_github import (
    API,
    ATTESTED,
    SECRET,
    WEB,
    _add,
    _refusal,
    _repo,
    _stored,
    _update,
)
from tests.unit.test_knowledge_source_github import fake as fake  # the fixture
from tests.unit.test_knowledge_source_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_github import key as key  # the fixture
from tests.unit.test_knowledge_source_github import world as world  # the fixture
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_sources import NS, ORG

INDEX = "Index: every issue is copied and kept current"
STEPS = ["credential", "permissions", "repositories", "private_repositories", "issues", "mode"]


def _lines(checks: list[Any]) -> list[tuple[str, str]]:
    """Each line's step and outcome."""
    return [
        (c["name"], c["outcome"]) if isinstance(c, dict) else (c.name, c.outcome) for c in checks
    ]


def _check() -> Any:
    return asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="issues")
        )
    )


def test_a_read_only_installation_passes_six_lines_on_a_dry_run(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, API, WEB, dry_run=True)))
    checks = out.probe.checks
    assert [c.name for c in checks] == STEPS
    assert {c.outcome for c in checks} == {"passed"}
    details = [c.detail for c in checks]
    assert details == [
        f"The App key signs and installation {INSTALLATION} answers",
        "issues: read, metadata: read",
        "2 of 2 repositories answer",
        "No repository is private",
        "1 issue listed on the first page",
        INDEX,
    ]
    assert world.store.rows == {}


def test_an_add_answers_the_same_lines_and_check_names_them_again(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(key)))
    assert [c.name for c in out.probe.checks] == STEPS
    assert out.probe.checks[-1].detail == INDEX
    checked = _check()
    assert checked.reachable and [c.name for c in checked.checks] == STEPS
    assert {c.outcome for c in checked.checks} == {"passed"}


# Fails when the check's mode line reads an empty card, so it names index while the
# card's terms forbid copies.
def test_check_names_the_mode_the_card_s_terms_leave(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    forbidden = json.dumps({"storage": "forbidden", "bounded_days": None, "note": ""})

    async def stored_card(src: Any) -> dict[str, Any]:
        return {"terms_override": forbidden}

    monkeypatch.setattr(catalog_admin, "stored_card", stored_card)
    mode = _check().checks[-1]
    assert (mode.name, mode.outcome) == ("mode", "attention")
    assert mode.detail != INDEX and "below index" in mode.detail


def test_an_installation_that_may_write_issues_is_refused_at_its_permissions_line(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.permissions |= {"issues": "write"}
    for dry_run in (True, False):
        refused = _refusal(app.handle_knowledge_source_add(_add(key, dry_run=dry_run)))
        assert (refused["reason"], refused["permissions"]) == (
            "permission_refused",
            ["issues:write"],
        )
        assert _lines(refused["checks"]) == [("credential", "passed"), ("permissions", "refused")]
        assert "issues: write" in refused["checks"][-1]["detail"]
    assert world.store.rows == {}


def test_an_item_that_reads_pull_requests_needs_an_installation_that_reads_them(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    items = [_repo(API, pulls=True), _repo(WEB, pulls=False)]
    refused = _refusal(app.handle_knowledge_source_add(_add(key, items=items)))
    assert (refused["code"], refused["reason"], refused["permissions"]) == (
        "CREDENTIAL_REFUSED",
        "permission_refused",
        ["pull_requests:read"],
    )
    assert _lines(refused["checks"]) == [("credential", "passed"), ("permissions", "refused")]
    assert refused["checks"][-1]["detail"].startswith("pull_requests: read is missing")
    assert world.store.rows == {}
    hub.permissions |= {"pull_requests": "read"}
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, items=items)))
    assert {c.outcome for c in out.probe.checks} == {"passed"}
    # `pulls` is held only when true: an item sent with false is the item without it.
    assert [i.get("pulls") for i in _stored(world).items] == [True, None]


def test_an_update_that_turns_pull_requests_on_is_checked_and_replaces_the_held_item(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key, API, WEB)))
    held = _stored(world).items[0]
    turned = held | {"pulls": True}
    refused = _refusal(app.handle_knowledge_source_update(_update(add_items=[turned])))
    assert (refused["reason"], refused["permissions"]) == (
        "permission_refused",
        ["pull_requests:read"],
    )
    assert _stored(world).items[0] == held
    hub.permissions |= {"pull_requests": "read"}
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[turned])))
    by_id = {i["id"]: i for i in _stored(world).items}
    assert sorted(by_id) == [API, WEB] and by_id[API] == turned
    # Turned off again: the held item without it, and no probe needs the permission.
    hub.permissions.pop("pull_requests")
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[held | {"pulls": False}])))
    assert {i["id"]: i for i in _stored(world).items}[API] == held


def test_a_private_repository_needs_attention_then_an_attestation(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    dry = asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, dry_run=True)))
    line = next(c for c in dry.probe.checks if c.name == "private_repositories")
    assert line.outcome == "attention" and line.detail.startswith(f"{SECRET} is private: ")
    assert [c.name for c in dry.probe.checks] == STEPS
    refused = _refusal(app.handle_knowledge_source_add(_add(key, API, SECRET)))
    assert refused["reason"] == "private_not_attested"
    assert _lines(refused["checks"]) == [
        ("credential", "passed"),
        ("permissions", "passed"),
        ("repositories", "passed"),
        ("private_repositories", "refused"),
    ]
    assert world.store.rows == {}
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(key, API, SECRET, kind_options=ATTESTED))
    )
    line = next(c for c in out.probe.checks if c.name == "private_repositories")
    assert (line.outcome, line.detail) == ("passed", "Attested")


def test_an_update_that_adds_a_private_repository_is_refused_with_its_lines(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    stored = _stored(world)
    refused = _refusal(app.handle_knowledge_source_update(_update(add_items=[_repo(SECRET)])))
    assert (refused["reason"], refused["repositories"]) == ("private_not_attested", [SECRET])
    assert refused["checks"][-1]["name"] == "private_repositories"
    assert refused["checks"][-1]["outcome"] == "refused"
    assert _stored(world) == stored


def test_a_repository_that_does_not_answer_is_refused_at_its_line(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    refused = _refusal(app.handle_knowledge_source_add(_add(key, API, "x/y", dry_run=True)))
    assert refused["reason"] == "repository_unreadable"
    assert refused["checks"][-1] == {
        "name": "repositories",
        "outcome": "refused",
        "detail": "x/y does not answer",
    }


@pytest.mark.parametrize(
    ("sent", "first"),
    [
        (
            "ghp_not-an-app",
            "The credential is not a GitHub App's id, installation id and private key",
        ),
        ("other-installation", f"Installation {INSTALLATION + 1} does not answer"),
    ],
)
def test_a_refused_credential_is_the_one_line(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], sent: str, first: str
) -> None:
    given = (
        credential(key[0], installation=INSTALLATION + 1) if sent == "other-installation" else sent
    )
    refused = _refusal(app.handle_knowledge_source_add(_add(key, credential=given, dry_run=True)))
    assert refused["checks"] == [{"name": "credential", "outcome": "refused", "detail": first}]


def test_check_answers_the_lines_a_refusal_reached(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    hub.queue(f"/repos/{API}", httpx.Response(404, json={"message": "Not Found"}))
    hub.repos.pop(API)
    checked = _check()
    assert not checked.reachable
    assert _lines(checked.checks)[-1] == ("repositories", "refused")


def test_no_line_holds_the_key(world: _World, hub: FakeGitHub, key: tuple[str, Any]) -> None:
    hub.permissions |= {"issues": "write"}
    refused = _refusal(app.handle_knowledge_source_add(_add(key)))
    hub.permissions = {"issues": "read", "metadata": "read"}
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, dry_run=True)))
    said = json.dumps(refused) + out.probe.model_dump_json()
    assert "PRIVATE KEY" not in said and key[0].splitlines()[1] not in said
