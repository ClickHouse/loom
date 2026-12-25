"""A `github` source's boards through the real operations in this process
(`_in_process.served`, a server that requires a token), over the GitHub API of the unit
tests' fake (`tests.unit.github_issues_fake`), written by sync turns run here into the
deployment's stores: a board rule proposes an open board of the repository's owner, which
inspect answers to the namespace's admin; the admin approves it by sending the held
repository item again with the board's number; the next turn lists the board and writes a
`member_of` link from its issue to the board, which `knowledge.get` reads with the board's
status and fields as attributes. A viewer of another namespace is answered as for a
missing source, and reads no member link of the board.

A defect these fail on: a proposal inspect does not answer, an approval that drops the
held item's other fields or answers no `boards_added`, a listing whose links a read does
not serve or serves without the board's attributes, and a board or its links read across
namespaces. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.core.secrets_at_rest import seal
from server.knowledge.app import item_links_read, item_links_write, links_expand
from server.knowledge.app.source_sync import run_sync
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.github_boards import BoardId, board_address
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.unit.github_issues_fake import READ_ONLY, FakeGitHub, credential, pem

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NAME = "repos"
REPO = "acme/widgets"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "widgets", "pulls": False}
READS_BOARDS = {**READ_ONLY, "organization_projects": "read"}
ISSUE = github.address(REPO, 5)
BOARD = board_address(BoardId("acme", 7))
FIELDS = (("PVTSSF_status", "Status", "SINGLE_SELECT"), ("PVTF_points", "Points", "NUMBER"))


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


@pytest.fixture
def hub(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """The repository with one issue, on an open board of its owner that a rule matches."""
    fake = FakeGitHub(key[1], permissions=dict(READS_BOARDS)).install(monkeypatch)
    fake.repo(REPO)
    fake.issue(REPO, 5, updated=10, title="The retry loop never ends", node_id="I_5")
    fake.board("acme", 7, title="Roadmap Q3", fields=FIELDS)
    fake.board_item(
        "acme", 7, repo=REPO, n=5, values={"PVTSSF_status": "In progress", "PVTF_points": 3}
    )
    return fake


def _seed(ch_client: Any, key: str, org: str, ns: str) -> None:
    """A source of the one repository REPO, as an add stores it."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM], sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", credential(key)),
            "created_by": "ana",
            "active": True,
        },
    )


async def _post(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    )


async def _ok(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> dict[str, Any]:
    r = await _post(client, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _member_edges(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in (answer.get("graph") or {}).get("edges", []) if e["relation"] == "member_of"]


async def test_an_approved_board_links_its_items_with_the_boards_fields(
    ch_client: Any,
    key: tuple[str, Any],
    hub: FakeGitHub,
    gate_open: None,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rule's proposal is not answered by inspect, the approval does not
    keep the held item or answer the board added, or the next turn's link is not read
    with the board's status and field values; or when a viewer of another namespace
    reads the source or the board's member link."""
    org, ns = unique_org("github-boards"), f"gb-{uuid.uuid4().hex[:8]}"
    other_ns = f"gb-other-{uuid.uuid4().hex[:8]}"
    _seed(ch_client, key[0], org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    outsider = mint_test_token(org=org, namespaces=[other_ns], roles=["viewer"], subject="bob")
    scope = {"org": org, "namespace": ns, "name": NAME}
    async with _in_process.served(monkeypatch) as client:
        await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**scope, "kind_options": {"board_rules": ["Roadmap *"]}},
        )
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        shown = await _ok(client, admin, "knowledge.source.inspect", scope)
        assert [
            (p["owner"], p["number"], p["title"], p["rule"]) for p in shown["proposed_boards"]
        ] == [("acme", 7, "Roadmap Q3", "Roadmap *")]
        assert shown["boards"] == []

        approved = await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**scope, "add_items": [{**ITEM, "boards": [7]}]},
        )
        assert approved["boards_added"] == ["acme/7"]
        [held] = approved["items"]
        assert (held["boards"], held.get("pulls")) == ([7], None)

        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        shown = await _ok(client, admin, "knowledge.source.inspect", scope)
        [board] = shown["boards"]
        assert (board["board"], board["status"], board["title"]) == ("acme/7", "ok", "Roadmap Q3")
        assert board["counts"]["member"] == 1 and board["fields"] == {
            "PVTSSF_status": "Status",
            "PVTF_points": "Points",
        }
        assert shown["proposed_boards"] == []

        links = {"authority": "all", "relations": ["member_of"]}
        read = await _ok(
            client,
            viewer,
            "knowledge.get",
            {"org": org, "namespace": ns, "source_uri": ISSUE, "links": links},
        )
        [edge] = _member_edges(read)
        assert (edge["from"], edge["to"], edge["authority"]) == (ISSUE, BOARD, "strong")
        assert edge["attributes"] == {
            "status": "In progress",
            "field.PVTSSF_status": "In progress",
            "field.PVTF_points": "3",
        }

        for at in (ns, other_ns):
            found = await _post(
                client, outsider, "knowledge.source.inspect", {**scope, "namespace": at}
            )
            assert found.status_code in (403, 404), found.text[:300]
            assert "Roadmap" not in found.text
            body = {"org": org, "namespace": at, "source_uri": BOARD, "links": links}
            got = await _post(client, outsider, "knowledge.get", body)
            assert got.status_code in (200, 403, 404), got.text[:300]
            assert ISSUE not in got.text
            if got.status_code == 200:
                assert _member_edges(got.json()) == []
