"""The org identity source against a server that requires sign-in: an org admin's own
session designates an assigned source with its identity stream on, over HTTP only; its
identity turns write the org's memberships, each group's members flattened through the
groups it holds, under the org's key; `org.identity_source` answers the source and its
last complete turn; a clear retires every membership before it answers; a replace keeps
the old directory until the new source's first complete turn; and a mirrored source
declares the org's evidence only with its dry run's `preview_sha256`, from the subject
that assigned it. The statements run on a real ClickHouse."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import ORG_NAMESPACE, ORG_SOURCE_ID
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.test_identity_stream import KINDS, PUT_IDENTITIES
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    POLL,
    _assign_notes,
    _assigned,
    _post,
)

SET = "org.set_identity_source"
GET = "org.identity_source"
CLAIM = "knowledge.source.worker.claim"
UPDATE = "knowledge.source.update"
# A second agent's home in the same org, holding a source assigned to it.
OTHER_WORKER, OTHER_HOME = "sa:fleet:tern", "fleet-tern"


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


def _whole_turn(
    base: str,
    worker: str,
    org: str,
    namespace: str,
    users: list[dict[str, Any]],
    groups: list[dict[str, Any]],
) -> None:
    """The source `notes` of `namespace` claims its identity turn and sends `users` and
    `groups` in one page that ends it complete."""
    claimed = _post(base, worker, CLAIM, {"org": org, **POLL, **KINDS})
    assert claimed.status_code == 200, claimed.text[:300]
    turn = claimed.json()
    assert turn["turn_kind"] == "identities", turn
    page = _post(
        base,
        worker,
        PUT_IDENTITIES,
        {
            "org": org,
            "namespace": namespace,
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


def _users(*addresses: str) -> list[dict[str, Any]]:
    return [
        {"id": f"u{n}", "name": a.split("@")[0], "email": a, "email_verified": True}
        for n, a in enumerate(addresses)
    ]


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
    groups = [
        {
            "id": "g-eng",
            "members": ["ana@example.com"],
            "member_groups": ["g-db"],
            "complete": True,
        },
        {"id": "g-db", "members": ["bo@example.com"], "complete": True},
    ]
    _whole_turn(
        control_plane_url,
        worker,
        org,
        HOME,
        _users("ana@example.com", "bo@example.com"),
        groups,
    )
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


def test_a_replace_keeps_the_old_directory_until_the_new_sources_first_complete_turn(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a replace retires the old directory's memberships before the new
    source's first complete turn, which would leave its groups admitting nobody, or when
    that turn leaves a group the new directory lacks."""
    org, worker, admin = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-replace"
    )
    groups = [
        {"id": "g-eng", "members": ["ana@example.com"], "complete": True},
        {"id": "g-old", "members": ["bo@example.com"], "complete": True},
    ]
    users = _users("ana@example.com", "bo@example.com")
    _whole_turn(control_plane_url, worker, org, HOME, users, groups)
    old = {"g-eng": ["ana@example.com"], "g-old": ["bo@example.com"]}
    assert _org_rows(ch_client, org) == old

    _assign_notes(
        control_plane_url,
        mint_test_token,
        ch_client,
        org,
        OTHER_WORKER,
        OTHER_HOME,
        identity_stream=True,
    )
    replaced = _post(
        control_plane_url, admin, SET, {"org": org, "namespace": OTHER_HOME, "name": "notes"}
    )
    assert replaced.status_code == 200, replaced.text[:300]
    assert (replaced.json()["namespace"], replaced.json()["last_complete_turn_at"]) == (
        OTHER_HOME,
        None,
    )
    assert _org_rows(ch_client, org) == old

    other = mint_test_token(
        org=org, namespaces=[OTHER_HOME], roles=["writer"], subject=OTHER_WORKER
    )
    _whole_turn(control_plane_url, other, org, OTHER_HOME, users, groups[:1])
    assert _org_rows(ch_client, org) == {"g-eng": ["ana@example.com"]}
    shown = _post(control_plane_url, admin, GET, {"org": org}).json()
    assert shown["namespace"] == OTHER_HOME and shown["last_complete_turn_at"] is not None


def test_a_mirrored_source_declares_the_orgs_evidence_with_its_dry_runs_hash(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored source's group evidence is widened to the org's directory
    without the `preview_sha256` of its dry run, by a namespace admin who did not assign
    the source, or when the stored declaration and the designated source are not shown
    on its `inspect`."""
    org, _worker, _admin = _designated(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "org-identity-evidence"
    )
    _assign_notes(
        control_plane_url,
        mint_test_token,
        ch_client,
        org,
        OTHER_WORKER,
        OTHER_HOME,
        access="mirrored",
    )
    host = mint_test_token(org=org, namespaces=[OTHER_HOME], roles=["admin"], subject=HOST)
    at = {"org": org, "namespace": OTHER_HOME, "name": "notes"}
    org_evidence = {"group_evidence": {"mode": "org"}}

    preview = _post(control_plane_url, host, UPDATE, {**at, **org_evidence, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    # The dry run reads the mirror's lists, so the server's flag leads its answer.
    assert next(iter(preview.json())) == "mirrored" and preview.json()["mirrored"] is True
    shown = preview.json()["group_evidence"]
    assert (shown["mode"], shown["identity_source"]) == ("org", [HOME, "notes"]), shown
    digest = shown["preview_sha256"]
    assert len(digest) == 64

    unconfirmed = _post(control_plane_url, host, UPDATE, {**at, **org_evidence})
    assert unconfirmed.status_code == 409, unconfirmed.text[:300]
    assert unconfirmed.json()["detail"]["reason"] == "preview_required"
    namespace_admin = mint_test_token(
        org=org, namespaces=[OTHER_HOME], roles=["admin"], subject="nia@example.com"
    )
    theirs = _post(
        control_plane_url, namespace_admin, UPDATE, {**at, **org_evidence, "preview_sha256": digest}
    )
    assert theirs.status_code == 403, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"

    confirmed = _post(
        control_plane_url, host, UPDATE, {**at, **org_evidence, "preview_sha256": digest}
    )
    assert confirmed.status_code == 200, confirmed.text[:300]
    inspected = _post(control_plane_url, host, "knowledge.source.inspect", at)
    assert inspected.status_code == 200, inspected.text[:300]
    evidence = inspected.json()["group_evidence"]
    assert (evidence["mode"], evidence["identity_source"]) == ("org", [HOME, "notes"]), evidence
