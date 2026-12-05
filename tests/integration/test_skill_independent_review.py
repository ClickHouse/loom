"""Only an administrator signed in as a person, who saved no part of a skill revision,
publishes it.

Over HTTP with minted tokens: check, save, decide, get. These tests fail when the author
of a draft, a service account, a writer or a caller with no token publishes it; when a
reader below WRITER is served a draft or anything but the published revision; when an
administrator publishes a draft that a token they minted or a child of that token
saved, before or after that token is revoked; or when a draft no person saved is not
published by one administrator.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from server.settings import settings
from tests.integration._eventually import acl_change_adopted
from tests.integration._skills import Space, folder, manifest_sha


@pytest.fixture
def space(control_plane_url: str) -> Space:
    return Space(control_plane_url, "skill-review")


def _audit_rows(ch_client: Any, space: Space) -> list[dict[str, Any]]:
    found = ch_client.query(
        "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
        "AND namespace = {ns:String} AND event_type = 'skill.decide' ORDER BY ts, row_hash",
        parameters={"org": space.org, "ns": space.ns},
    )
    return [{"actor": actor, **json.loads(subject)} for actor, subject in found.result_rows]


def test_publishing_a_skill_requires_an_independent_human_administrator(
    space: Space, ch_client: Any
) -> None:
    name = space.name()
    files = folder(name)
    author = space.person("author@example.test", "writer")
    reviewer = space.person("reviewer@example.test")
    viewer = space.token("sa:skill-viewer", "viewer")

    checked = space.ok("skill.check", author, files=files)
    assert (checked["ok"], checked["content_sha256"]) == (True, manifest_sha(files))
    saved = space.save(author, files)
    assert saved["content_sha256"] == checked["content_sha256"]

    # A draft reaches no reader below WRITER.
    assert space.ok("skill.get", viewer, name=name)["found"] is False
    assert space.ok("skill.list", viewer, kind="team")["total"] == 0

    anonymous = space.publish(None, name, saved)
    assert anonymous.status_code == (401 if settings.auth_required else 403), anonymous.text
    refusals = {
        # The op is an administrator's.
        "a writer": (author, ""),
        "a service account": (
            space.token("sa:skill-admin", "admin"),
            "This token is a service account's. Publishing needs an administrator signed in "
            "as a person.",
        ),
        # The author, signed in again as an administrator.
        "the author": (
            space.person("Author@Example.test"),
            "You contributed to this revision (author@example.test)",
        ),
    }
    for who, (bearer, says) in refusals.items():
        refused = space.publish(bearer, name, saved)
        assert refused.status_code == 403, (who, refused.text)
        assert says in refused.text, (who, refused.text)
    # The hash of other text is no approval of this one.
    stale = space.publish(reviewer, name, {**saved, "content_sha256": "0" * 64})
    assert stale.status_code == 409 and saved["content_sha256"] not in stale.text, stale.text
    assert [row["act"] for row in space.acts(ch_client, name)] == ["save"]
    assert _audit_rows(ch_client, space) == []

    published = space.publish(reviewer, name, saved)
    assert published.status_code == 200, published.text
    assert published.json() == {
        "namespace": space.ns,
        "name": name,
        "decision": "publish",
        "revision": 1,
        "content_sha256": saved["content_sha256"],
        "state": "published",
        "revision_state": "published",
        "published_revision": 1,
    }
    # The same decision again writes nothing and answers the same.
    assert space.publish(reviewer, name, saved).json() == published.json()
    rows = space.acts(ch_client, name)
    assert [(row["seq"], row["act"], row["revision"]) for row in rows] == [
        (1, "save", 1),
        (2, "publish", 1),
    ]
    assert rows[1]["actor"] == "human:reviewer@example.test"
    [recorded] = _audit_rows(ch_client, space)
    assert recorded == {
        "actor": "human:reviewer@example.test",
        "name": name,
        "revision": 1,
        "content_sha256": saved["content_sha256"],
        "decision": "publish",
        "author": "human:author@example.test",
        "contributors": ["author@example.test"],
        "note_sha256": recorded["note_sha256"],
        "note_chars": 0,
    }

    # A viewer reads the published revision, and who approved it.
    got = space.ok("skill.get", viewer, name=name)
    assert (got["found"], got["revision"], got["revision_state"]) == (True, 1, "published")
    assert (got["content"], got["unserved_content"]) == (files[0]["text"], "")
    assert (got["content_sha256"], got["state"]) == (saved["content_sha256"], "published")
    assert (got["author"], got["approved_by"]) == (
        "human:author@example.test",
        "human:reviewer@example.test",
    )
    assert got["published_at"] and got["open_draft"] is None
    [listed] = space.ok("skill.list", viewer, kind="team")["skills"]
    assert (listed["name"], listed["published_revision"], listed["latest_revision"]) == (name, 1, 1)


def _revoke(base: str, org: str, subject: str) -> None:
    from server.auth.jwt import mint_token

    operator = mint_token(
        subject="ops@example.com",
        org="ops",
        namespaces=["*"],
        roles=["platform_admin"],
        is_service_account=False,
    )
    revoked = httpx.post(
        f"{base}/v1/admin/revoke_subject",
        json={"org": org, "subject": subject, "reason": "skill review test"},
        headers={"Authorization": f"Bearer {operator}"},
        timeout=30.0,
    )
    assert revoked.status_code == 200, revoked.text


def test_an_administrator_never_publishes_what_a_token_they_minted_saved(
    space: Space, ch_client: Any
) -> None:
    alice, bob = space.person("alice@example.test"), space.person("bob@example.test")
    # A token Alice minted, and a token minted from that one: both name her as creator,
    # and act within the grant she holds.
    space.ok("grants.create", alice, subject="alice@example.test", role="admin")
    acl_change_adopted()
    minted_subject = f"sa:alice-notes-{space.ns}"
    minted = space.token(minted_subject, creator="alice@example.test")
    claims = pyjwt.decode(minted, options={"verify_signature": False})
    child = space.token(
        f"sa:alice-notes-child-{space.ns}",
        creator="alice@example.test",
        parents=[claims["jti"]],
        parent_subjects=[minted_subject],
        parent_iats=[claims["iat"]],
    )
    first, second = space.name("minted"), space.name("child")
    drafts = {
        first: space.save(minted, folder(first)),
        second: space.save(child, folder(second)),
    }
    for name, saved in drafts.items():
        refused = space.publish(alice, name, saved)
        assert refused.status_code == 403, refused.text
        assert "You contributed to this revision (alice@example.test)" in refused.text

    # Revoking the token does not make its creator independent of what it saved.
    _revoke(space.base, space.org, minted_subject)
    deadline = time.monotonic() + 30
    while space.post("skill.list", minted, kind="team").status_code == 200:
        assert time.monotonic() < deadline, "the revoked token is still served"
        time.sleep(0.2)
    for name, saved in drafts.items():
        refused = space.publish(alice, name, saved)
        assert refused.status_code == 403, refused.text
        assert [row["act"] for row in space.acts(ch_client, name)] == ["save"]

    for name, saved in drafts.items():
        published = space.publish(bob, name, saved)
        assert published.status_code == 200, published.text
        assert published.json()["published_revision"] == 1
        assert [(row["act"], row["actor"]) for row in space.acts(ch_client, name)][1:] == [
            ("publish", "human:bob@example.test")
        ]


def test_one_administrator_publishes_a_draft_no_person_saved(space: Space) -> None:
    name = space.name()
    saved = space.save(space.token("sa:importer"), folder(name))
    got = space.ok("skill.get", space.token("sa:importer"), name=name, revision=1)
    assert got["contributors"] == ["sa:importer"]
    published = space.publish(space.person("carol@example.test"), name, saved)
    assert published.status_code == 200, published.text
    assert (published.json()["state"], published.json()["published_revision"]) == ("published", 1)
