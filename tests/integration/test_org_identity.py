"""The org identity source against a server that requires sign-in: an org admin's own
session designates an assigned source with its identity stream on, over HTTP only; its
identity turns write the org's memberships, each group's members flattened through the
groups it holds, under the org's key; `org.identity_source` answers the source and its
last complete turn; a clear retires every membership before it answers. The statements
run on a real ClickHouse."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import ORG_NAMESPACE, ORG_SOURCE_ID
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.test_identity_stream import KINDS, PUT_IDENTITIES
from tests.integration.test_source_worker_turn_ch import HOME, POLL, _assigned, _post

SET = "org.set_identity_source"
GET = "org.identity_source"
CLAIM = "knowledge.source.worker.claim"


@pytest.fixture(autouse=True)
def _signed_in(control_plane_url: str) -> None:
    if not auth_on_sync(control_plane_url):
        pytest.skip("an org identity source is designated only by a person's own sign-in")


def _admin(mint: Any, org: str, *, session: bool = True) -> str:
    """An org admin; with `session`, the admin's own primary sign-in session."""
    extra: dict[str, Any] = (
        {
            "is_service_account": False,
            "session_id": f"s-{uuid.uuid4().hex[:8]}",
            "first_party": True,
        }
        if session
        else {}
    )
    return str(
        mint(org=org, namespaces=["*"], roles=["org_admin"], subject="ops@example.com", **extra)
    )


def _designated(
    base: str, mint: Any, ch_client: Any, sources: Any, label: str
) -> tuple[str, str, str]:
    """A fresh org whose source `notes` streams its users and groups and is designated the
    org's identity source: the org, the worker's token and the admin's session."""
    org, worker = _assigned(base, mint, ch_client, sources, label, identity_stream=True)
    admin = _admin(mint, org)
    answer = _post(base, admin, SET, {"org": org, "namespace": HOME, "name": "notes"})
    assert answer.status_code == 200, answer.text[:300]
    assert (answer.json()["namespace"], answer.json()["name"]) == (HOME, "notes")
    return org, worker, admin


def _org_rows(ch_client: Any, org: str) -> dict[str, list[str]]:
    """The org's live flattened memberships, by group, past its over-cap row."""
    rows = ch_client.query(
        "SELECT `group`, members FROM loom.knowledge_group_members FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_id = {sid:String} "
        "AND NOT deleted AND `group` != {cap:String} ORDER BY `group`",
        parameters={"org": org, "ns": ORG_NAMESPACE, "sid": ORG_SOURCE_ID, "cap": CAP_GROUP},
    ).result_rows
    return {str(g): sorted(m) for g, m in rows}


def test_an_org_admin_designates_reads_and_clears_the_identity_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a set is not answered with the source, when the read does not name it,
    or when a clear leaves it named."""
    org, _worker, admin = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-set"
    )
    shown = _post(control_plane_url, admin, GET, {"org": org})
    assert shown.status_code == 200, shown.text[:300]
    assert (shown.json()["namespace"], shown.json()["name"]) == (HOME, "notes")
    assert shown.json()["last_complete_turn_at"] is None

    cleared = _post(control_plane_url, admin, SET, {"org": org, "clear": True})
    assert cleared.status_code == 200, cleared.text[:300]
    after = _post(control_plane_url, admin, GET, {"org": org}).json()
    assert (after["namespace"], after["name"], after["kept_out"]) == (None, None, None)


def test_a_source_without_its_identity_stream_is_refused(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    org, _worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-off"
    )
    refused = _post(
        control_plane_url,
        _admin(mint_test_token, org),
        SET,
        {"org": org, "namespace": HOME, "name": "notes"},
    )
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "identity_stream_off"


def test_only_an_org_admins_own_session_designates(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a token an org admin minted, or a namespace admin's session, may set the
    org's identity source."""
    org, _worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "org-identity-who",
        identity_stream=True,
    )
    body = {"org": org, "namespace": HOME, "name": "notes"}
    minted = _post(control_plane_url, _admin(mint_test_token, org, session=False), SET, body)
    assert minted.status_code == 403, minted.text[:300]
    namespace_admin = mint_test_token(
        org=org,
        namespaces=[HOME],
        roles=["admin"],
        subject="nia@example.com",
        is_service_account=False,
        session_id="s-ns",
        first_party=True,
    )
    assert _post(control_plane_url, namespace_admin, SET, body).status_code == 403
    assert _post(control_plane_url, namespace_admin, GET, {"org": org}).status_code == 403


def test_on_mcp_the_set_is_hidden_and_says_where_the_person_decides(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from server.transport.mcp_op import PERSON_DECISION, hidden_refusal

    org = unique_org("org-identity-mcp")
    headers = {
        "Authorization": f"Bearer {_admin(mint_test_token, org)}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_op",
            "arguments": {"op": SET, "arguments": {"org": org, "namespace": HOME, "name": "notes"}},
        },
    }
    answered = httpx.post(f"{control_plane_url}/mcp", json=call, headers=headers, timeout=60)
    assert answered.status_code == 200, answered.text[:400]
    result = answered.json()["result"]
    assert result.get("isError") is True, result
    body = result["structuredContent"]
    expected = hidden_refusal(SET, None)
    assert expected is not None and body["code"] == "OP_NOT_ON_MCP", body
    assert body["instead"].startswith(f"{PERSON_DECISION}: "), body


def test_a_complete_turn_writes_the_orgs_flattened_memberships_and_a_clear_retires_them(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a designated source's turn does not write each group's members flattened
    through the groups it holds under the org's key, when the read does not show the
    turn's time, or when a clear leaves a membership live."""
    org, worker, admin = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-turn"
    )
    claimed = _post(control_plane_url, worker, CLAIM, {"org": org, **POLL, **KINDS})
    assert claimed.status_code == 200, claimed.text[:300]
    turn = claimed.json()
    assert turn["turn_kind"] == "identities", turn
    users = [
        {"id": "u1", "name": "Ana", "email": "ana@example.com", "email_verified": True},
        {"id": "u2", "name": "Bo", "email": "bo@example.com", "email_verified": True},
    ]
    groups = [
        {
            "id": "g-eng",
            "members": ["ana@example.com"],
            "member_groups": ["g-db"],
            "complete": True,
        },
        {"id": "g-db", "members": ["bo@example.com"], "complete": True},
    ]
    page = _post(
        control_plane_url,
        worker,
        PUT_IDENTITIES,
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "claim": turn["claim"],
            "seq": 1,
            "users": users,
            "groups": groups,
            "done": True,
            "complete": True,
        },
    )
    assert page.status_code == 200, page.text[:300]
    assert _org_rows(ch_client, org) == {
        "g-db": ["bo@example.com"],
        "g-eng": ["ana@example.com", "bo@example.com"],
    }
    shown = _post(control_plane_url, admin, GET, {"org": org}).json()
    assert shown["last_complete_turn_at"] is not None, shown
    assert (shown["depth_cut"], shown["cycle_cut"]) == (0, 0), shown

    assert _post(control_plane_url, admin, SET, {"org": org, "clear": True}).status_code == 200
    assert _org_rows(ch_client, org) == {}


def test_org_identity_source_out_of_reach_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Another org's admin reading this org's identity source is answered as for an org
    nobody uses, and is shown nothing of the source."""
    org, _worker, _admin_a = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-leak-get"
    )
    other, nobody = unique_org("org-identity-other"), unique_org("org-identity-nobody")
    admin_b = _admin(mint_test_token, other)
    theirs = _post(control_plane_url, admin_b, GET, {"org": org})
    absent = _post(control_plane_url, admin_b, GET, {"org": nobody})
    assert theirs.status_code == absent.status_code and theirs.status_code >= 400
    assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")
    assert "notes" not in theirs.text


def test_org_set_identity_source_out_of_reach_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Another org's admin designating or clearing this org's identity source is answered
    as for an org nobody uses, and the designation stays."""
    org, _worker, admin_a = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-leak-set"
    )
    other, nobody = unique_org("org-identity-other"), unique_org("org-identity-nobody")
    admin_b = _admin(mint_test_token, other)
    for body in ({"namespace": HOME, "name": "notes"}, {"clear": True}):
        theirs = _post(control_plane_url, admin_b, SET, {"org": org, **body})
        absent = _post(control_plane_url, admin_b, SET, {"org": nobody, **body})
        assert theirs.status_code == absent.status_code and theirs.status_code >= 400
        assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")
    kept = _post(control_plane_url, admin_a, GET, {"org": org}).json()
    assert (kept["namespace"], kept["name"]) == (HOME, "notes")
