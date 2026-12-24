"""A grant of a collection to `public`, against a live server that requires a bearer.

The person `ana`, an org admin, makes each case's collection P and its child C, each
with a document of a word of its own. A dry run counts what the grant opens and grants
nothing; the confirm with the dry run's hash grants, answering the dry run's counts and
those taken again; a new grant on P or another admin's dry run refuses the confirm. The
grant opens P alone to a read for the audience `public`, and a collection moved under P
stays closed to it. An admin of a collection who is not an org admin is refused, and an
org admin with no grant on P is answered as for a missing collection. What a move
journals is in `test_governance_routes.py`, which reads the journal in its own process.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import without_request_id
from tests.integration._eventually import ACL_OPS, acl_change_adopted
from tests.integration._resources import auth_on_sync, past_rate_limit_sync, unique_org

PHRASE = "quarterly renewal plan"


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """Who may grant public is checked only where a call needs a bearer, so the file skips
    on a server that admits one without (the numbered integration parts run with auth
    off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@dataclass
class Org:
    base: str
    org: str
    mint: Callable[..., str]

    def token(self, subject: str, *roles: str) -> str:
        """A dashboard session of the person `subject`, pinned to no user: a first-party
        one, so an org admin's own authority (`authz.org_wide_admin`) holds on it."""
        return self.mint(
            org=self.org,
            namespaces=["*"],
            roles=list(roles),
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            first_party=True,
            ttl_seconds=1800,
        )

    def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        sent = {"org": self.org, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=sent, headers=headers, timeout=60)
        )

    def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        if op in ACL_OPS:
            acl_change_adopted()
        return dict(r.json())


@dataclass
class Case:
    p: str
    c: str
    # A word of each collection's document, by collection.
    words: dict[str, str]


@pytest.fixture(scope="module")
def org(control_plane_url: str, mint_test_token: Any) -> Org:
    return Org(base=control_plane_url, org=unique_org("public-grant"), mint=mint_test_token)


@pytest.fixture(scope="module")
def ana(org: Org) -> str:
    return org.token("ana", "org_admin", "admin", "writer")


def _case(org: Org, ana: str) -> Case:
    tag = uuid.uuid4().hex[:6]
    case = Case(p=f"col-p-{tag}", c=f"col-c-{tag}", words={})
    org.ok(ana, "collection.create", {"namespace": case.p})
    org.ok(ana, "collection.create", {"namespace": case.c, "parent": case.p})
    for namespace in (case.p, case.c):
        word = f"zqpub{uuid.uuid4().hex[:10]}"
        case.words[namespace] = word
        org.ok(
            ana,
            "knowledge.upsert",
            {"namespace": namespace, "source_uri": f"doc/{tag}", "content": f"{word} {PHRASE}"},
        )
    return case


def _public(case: Case, **fields: Any) -> dict[str, Any]:
    return {"namespace": case.p, "subject": "public", "role": "viewer", **fields}


def _dry_run(org: Org, token: str, case: Case) -> dict[str, Any]:
    out = org.ok(token, "grants.create", _public(case, dry_run=True))
    assert out["granted"] is False and out["granted_at"] is None, out
    return dict(out["preview"])


def _subjects(org: Org, token: str, case: Case) -> set[str]:
    listed = org.ok(token, "grants.list", {"namespace": case.p})
    return {str(g["subject"]) for g in listed["rows"]}


def _served_to_public(org: Org, token: str, case: Case) -> set[str]:
    """The collections of the case a search for the audience `public` serves."""
    body = {
        "namespace": case.p,
        "namespace_scope": "all_mine",
        "query": PHRASE,
        "top_k": 50,
        "coverage": "full",
        "audience": "public",
    }
    answer = org.post(token, "knowledge.search", body)
    assert answer.status_code == 200, answer.text[:400]
    return {ns for ns, word in case.words.items() if word in answer.text}


def _audited(ch_client: Any, org: Org, case: Case) -> list[dict[str, Any]]:
    """The subjects of the `grants.create` audit rows on P that granted, once one landed
    or 30 s passed: an op's audit row lands after its answer."""
    sql = (
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND namespace = {ns:String} AND event_type = 'grants.create'"
        " AND JSONExtractBool(subject, 'dry_run') = false"
    )
    deadline = time.monotonic() + 30
    while True:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
        rows = ch_client.query(sql, parameters={"org": org.org, "ns": case.p})
        if rows.result_rows or time.monotonic() > deadline:
            return [json.loads(row[0]) for row in rows.result_rows]
        time.sleep(1)


def test_a_dry_run_counts_and_grants_nothing(org: Org, ana: str) -> None:
    """Fails when a dry run, or a grant to public sent without the hash, writes a grant,
    or when two dry runs of an unchanged collection answer different counts or hashes."""
    case = _case(org, ana)
    first = _dry_run(org, ana, case)
    assert first["items_readable"] >= 1 and len(first["preview_sha256"]) == 64
    unhashed = org.ok(ana, "grants.create", _public(case))
    assert unhashed["granted"] is False
    assert unhashed["preview"] == first
    assert "public" not in _subjects(org, ana, case)


def test_a_confirm_grants_the_collection_alone_with_both_counts(
    org: Org, ana: str, ch_client: Any
) -> None:
    """Fails when a document added between the dry run and its confirm refuses the
    confirm, when the answer or the op's audit row lacks the dry run's counts or those
    taken again, or when the grant opens the collection's child to the public."""
    case = _case(org, ana)
    preview = _dry_run(org, ana, case)
    org.ok(
        ana,
        "knowledge.upsert",
        {"namespace": case.p, "source_uri": "doc/added", "content": f"added {PHRASE}"},
    )
    out = org.ok(ana, "grants.create", _public(case, preview_sha256=preview["preview_sha256"]))
    assert out["granted"] is True and out["granted_at"]
    n0 = preview["items_readable"]
    assert (out["previewed"]["items_readable"], out["applied"]["items_readable"]) == (n0, n0 + 1)
    assert "public" in _subjects(org, ana, case)
    assert _served_to_public(org, ana, case) == {case.p}
    (audited,) = _audited(ch_client, org, case)
    assert audited["preview_sha256"] == preview["preview_sha256"]
    assert audited["previewed"]["items_readable"] == n0
    assert audited["applied"]["items_readable"] == n0 + 1


def test_a_changed_collection_or_another_admins_dry_run_refuses_the_confirm(
    org: Org, ana: str
) -> None:
    """Fails when a confirm grants after a new grant on the collection, or with the hash
    of another admin's dry run."""
    case = _case(org, ana)
    stale = _dry_run(org, ana, case)["preview_sha256"]
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "cy", "role": "admin"})
    refused = org.post(ana, "grants.create", _public(case, preview_sha256=stale))
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "preview_changed"
    cy = org.token("cy", "org_admin", "admin", "writer")
    theirs = _dry_run(org, cy, case)["preview_sha256"]
    refused = org.post(ana, "grants.create", _public(case, preview_sha256=theirs))
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "preview_required"
    assert "public" not in _subjects(org, ana, case)


def test_only_an_org_admin_grants_public_and_only_as_viewer(org: Org, ana: str) -> None:
    """Fails when an admin of a collection who is not an org admin, or a grant of more
    than viewer, is answered with anything but its refusal."""
    bob = org.token("bob", "writer")
    own = f"col-bob-{uuid.uuid4().hex[:6]}"
    org.ok(bob, "collection.create", {"namespace": own})
    refused = org.post(
        bob,
        "grants.create",
        {"namespace": own, "subject": "public", "role": "viewer", "dry_run": True},
    )
    assert refused.status_code == 403, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "public_grant_admin"
    case = _case(org, ana)
    refused = org.post(ana, "grants.create", {**_public(case), "role": "writer"})
    assert refused.status_code == 422, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "public_grant_role"


def test_an_org_admin_with_no_grant_is_answered_as_for_a_missing_collection(
    org: Org, ana: str
) -> None:
    """Fails when an org admin who holds no grant on the collection learns from the
    answer that it exists."""
    case = _case(org, ana)
    dee = org.token("dee", "org_admin", "admin", "writer")
    absent = f"col-p-{uuid.uuid4().hex[:6]}"
    held = org.post(dee, "grants.create", _public(case, dry_run=True))
    missing = org.post(dee, "grants.create", {**_public(case, dry_run=True), "namespace": absent})
    assert held.status_code == missing.status_code != 200, held.text[:400]
    shown = json.dumps(without_request_id(held)).replace(case.p, "<ns>")
    unknown = json.dumps(without_request_id(missing)).replace(absent, "<ns>")
    assert shown == unknown


def test_a_collection_moved_under_a_public_one_stays_closed_to_the_public(
    org: Org, ana: str
) -> None:
    """Fails when a collection moved under one granted to `public` and `everyone` is served
    to a read for the audience `public`, which reads only the collection it was granted,
    or not to an org member, who reads it through `everyone` on its new parent."""
    case = _case(org, ana)
    preview = _dry_run(org, ana, case)
    org.ok(ana, "grants.create", _public(case, preview_sha256=preview["preview_sha256"]))
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "everyone", "role": "viewer"})
    moved = f"col-d-{uuid.uuid4().hex[:6]}"
    word = f"zqpub{uuid.uuid4().hex[:10]}"
    org.ok(ana, "collection.create", {"namespace": moved})
    org.ok(
        ana,
        "knowledge.upsert",
        {"namespace": moved, "source_uri": "doc/moved", "content": f"{word} {PHRASE}"},
    )
    case.words[moved] = word
    org.ok(ana, "collection.move", {"namespace": moved, "parent": case.p})
    assert _served_to_public(org, ana, case) == {case.p}
    eve = org.token("eve", "writer")
    body = {"namespace": moved, "namespace_scope": "this", "query": PHRASE, "top_k": 10}
    read = org.post(eve, "knowledge.search", body)
    assert read.status_code == 200 and word in read.text, read.text[:400]
