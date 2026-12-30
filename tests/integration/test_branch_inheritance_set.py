"""`code.repo.set_access` and a branch's trunk readers, over HTTP on a server that requires a
token, against a real ClickHouse: the real op, gates, grant reads, registry and directory
rows, the op's audit subject and the governance outbox.

Each test registers a repository of its own: a trunk T on `main` and two branches, B1 set
not to take T's readers and B3 taking them, each with its registry row (`loom.code_repos`)
and its directory row, served in this process with sign-in required. The journal store is
on, so a governed write records its restrictive change before it and its widening change
after it in `loom.governance_outbox`. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from server.code.domain import inheritance
from server.core.ch import get_client
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@dataclass
class Repository:
    trunk: str
    b1: str
    b3: str


@dataclass
class Suite:
    client: httpx.AsyncClient
    org: str
    audits: list[dict[str, Any]] = field(default_factory=list)

    def token(self, subject: str, namespaces: list[str], roles: list[str], org: str = "") -> str:
        from server.auth.jwt import mint_token

        return mint_token(
            subject=subject,
            org=org or self.org,
            namespaces=namespaces,
            roles=roles,
            ttl_seconds=600,
            is_service_account=False,
        )

    async def call(self, token: str, namespace: str, **body: Any) -> httpx.Response:
        return await self.client.post(
            "/v1/code.repo.set_access",
            json={"org": self.org, "namespace": namespace, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, namespace: str, **body: Any) -> dict[str, Any]:
        r = await self.call(token, namespace, **body)
        assert r.status_code == 200, (r.status_code, r.text[:500])
        answer: dict[str, Any] = r.json()
        return answer

    async def repository(self, classification: str, policies: tuple[str, str, str]) -> Repository:
        """A repository of this org: T, B1 and B3 under `classification`, with the join
        policies `policies` in that order."""
        from server.code.app.index import repo_registry
        from server.code.app.index.registry import insert_first_row

        tag = uuid.uuid4().hex[:6]
        names = Repository(f"code-app-{tag}", f"code-app-{tag}-1-0", f"code-app-{tag}-1-3")
        branches = (
            (names.trunk, "main", inheritance.UNDECIDED),
            (names.b1, "release/1.0", inheritance.NO),
            (names.b3, "release/1.3", inheritance.YES),
        )
        for (namespace, branch, value), policy in zip(branches, policies, strict=True):
            await repo_registry.insert_entry(
                org=self.org,
                namespace=namespace,
                repo=f"acme/app-{tag}",
                git_remote=f"https://example.com/acme/app-{tag}.git",
                branch=branch,
                classification=classification,
                join_policy=policy,
                github_token="",
                path_prefixes=[],
                exclude=[],
                created_by="inheritance-suite",
                inherits_trunk_access=value,
            )
            await insert_first_row(
                get_client(),
                org=self.org,
                namespace=namespace,
                description=f"acme/app-{tag} @ {branch}",
                restricted=classification == "restricted",
                join_policy=policy,
            )
        assert await repo_registry.read_registry()
        return names

    async def grant(self, namespace: str, subject: str, role: str) -> None:
        from server.auth import revocation
        from server.core.datetimes import naive_utc_now
        from server.identity.store import grants

        await grants.insert_row(
            {
                "org": self.org,
                "namespace": namespace,
                "subject": subject,
                "role": role,
                "granted_at": naive_utc_now().replace(microsecond=0),
                "granted_by": "inheritance-suite",
                "revoked_at": None,
                "expires_at": None,
                "reason": "",
                "version": 1,
                "status": "active",
            }
        )
        await revocation.refresh()

    async def missing(self, token: str, namespace: str) -> bool:
        """Whether a code read of `namespace` gets the answer a namespace of the org that
        does not exist gets, the name aside."""
        ghost = f"code-ghost-{uuid.uuid4().hex[:6]}"
        hidden, unknown = await self.read(token, namespace), await self.read(token, ghost)
        return (hidden.status_code, hidden.text.replace(namespace, ghost)) == (
            unknown.status_code,
            unknown.text,
        )

    async def refused(self, token: str, namespace: str, trunk: str) -> bool:
        """Whether a code read of the standard repository namespace `namespace` is refused
        as one the caller holds no grant on, in words that never name its `trunk`."""
        r = await self.read(token, namespace)
        detail = r.json()["detail"]
        return (r.status_code, detail["reason"]) == (403, "NO_REPO_ACCESS") and (
            trunk not in detail["message"].replace(namespace, "")
        )

    async def read(self, token: str, namespace: str) -> httpx.Response:
        """A code read of `namespace`: its index status."""
        return await self.client.post(
            "/v1/code.index_status",
            json={"org": self.org, "namespace": namespace},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def stored(self, namespace: str) -> dict[str, Any]:
        """The namespace's registry row as stored now."""
        from server.code.store.index import CodeRepo

        row = await CodeRepo().code_repo_row(self.org, namespace)
        assert row is not None
        return row

    async def records(self, namespace: str) -> list[tuple[str, dict[str, Any]]]:
        """(effect, body) of each `code_repos` outbox record filed on `namespace`."""
        rows = await get_client().query_all(
            "SELECT effect, body FROM loom.governance_outbox "
            "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'code_repos' "
            "ORDER BY committed_at",
            params={"org": self.org, "ns": namespace},
        )
        return [(str(r["effect"]), json.loads(r["body"])) for r in rows]

    async def audit(self, count: int) -> list[dict[str, Any]]:
        """The subjects of the first `count` audit rows, once the calls emitted them."""
        for _ in range(100):
            if len(self.audits) >= count:
                break
            await asyncio.sleep(0.02)
        return self.audits[:count]


def _fields(records: list[tuple[str, dict[str, Any]]], effect: str) -> set[str]:
    """The fields the records of `effect` name as changed."""
    return {
        name
        for kind, body in records
        if kind == effect
        for row in body["rows"]
        for name in row["fields"]
    }


@pytest.fixture
async def suite(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Suite]:
    """A fresh org served in this process with sign-in required and the journal store on:
    the real operations, gates and grant cache."""
    from server.auth.context import set_current_auth
    from server.code.domain.index.repos import set_registry_repos
    from server.identity.app import namespace_classification
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.observability import audit
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    client = get_client()
    await client.connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    audits: list[dict[str, Any]] = []

    async def emitted(*, event_type: str, subject: dict[str, Any], **_: Any) -> None:
        if event_type == "code.repo.set_access":
            audits.append(subject)

    monkeypatch.setattr(audit, "emit_unawaited", emitted)
    app = HTTPApplication()
    app.include_router(http_transport.build_router())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield Suite(http, unique_org("inherit-set"), audits)
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)
        set_registry_repos([], frozenset())
        namespace_classification.reset()
        await client.disconnect()


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every process runs the release: the gate reads a branch through its trunk."""
    from server.code.app.index import inheritance_state

    monkeypatch.setattr(inheritance_state, "_applied", True)


async def _trunk_reader(suite: Suite, repo: Repository) -> str:
    """A token that names only the trunk, for a reader with a grant there."""
    await suite.grant(repo.trunk, "tia", "viewer")
    return suite.token("tia", [repo.trunk], ["viewer"])


async def test_a_trunk_change_reaches_the_branches_that_take_its_readers(suite: Suite) -> None:
    """Fails when a classification change on the trunk leaves B3, which takes its readers,
    standard under a restricted trunk, changes B1, which keeps its own, or goes unrecorded."""
    repo = await suite.repository("standard", ("approval", "approval", "approval"))
    await suite.grant(repo.trunk, "dana", "admin")
    dana = suite.token("dana", [repo.trunk], ["admin"])

    out = await suite.ok(dana, repo.trunk, classification="restricted")
    assert (out["classification"], out["join_policy"]) == ("restricted", "approval")
    assert (out["applied_to"], out["left_unchanged"]) == ([repo.b3], [repo.b1])
    stored = {ns: await suite.stored(ns) for ns in (repo.trunk, repo.b1, repo.b3)}
    assert {ns: row["classification"] for ns, row in stored.items()} == {
        repo.trunk: "restricted",
        repo.b1: "standard",
        repo.b3: "restricted",
    }
    assert stored[repo.b3]["inherits_trunk_access"] == inheritance.YES
    for namespace in (repo.trunk, repo.b3):
        assert "classification" in _fields(await suite.records(namespace), "restrictive")
    assert await suite.records(repo.b1) == []
    (subject,) = await suite.audit(1)
    assert (subject["applied_to"], subject["inheritance_turned_off"]) == ([repo.b3], False)


async def test_a_restricted_branch_stops_taking_its_trunk_readers(
    suite: Suite, applied: None
) -> None:
    """Fails when B3, set restricted under a standard trunk, keeps its value, so a later
    change could give it the trunk's readers again without a call of its own; or when a
    reader of the trunk still reads it, or can tell it from a name that does not exist."""
    repo = await suite.repository("standard", ("open", "open", "open"))
    await suite.grant(repo.b3, "bea", "admin")
    bea = suite.token("bea", [repo.b3], ["admin"])
    tia = await _trunk_reader(suite, repo)
    assert (await suite.read(tia, repo.b3)).status_code == 200

    out = await suite.ok(bea, repo.b3, classification="restricted", join_policy="approval")
    assert (out["inheritance_turned_off"], out["inherits_trunk_access"]) == (True, False)
    assert (await suite.stored(repo.b3))["inherits_trunk_access"] == inheritance.NO
    assert await suite.missing(tia, repo.b3)
    restrictive = _fields(await suite.records(repo.b3), "restrictive")
    assert {"inherits_trunk_access", "classification"} <= restrictive
    (subject,) = await suite.audit(1)
    assert subject["inheritance_turned_off"] is True


async def test_a_stricter_join_policy_stops_it_and_keeps_it_off(
    suite: Suite, applied: None
) -> None:
    """Fails when an approval rule on B3 under an open trunk leaves its value on, or a
    reader of the trunk reading it, or when turning it on again is taken while the rule
    stays stricter."""
    repo = await suite.repository("standard", ("open", "open", "open"))
    await suite.grant(repo.b3, "bea", "admin")
    bea = suite.token("bea", [repo.b3], ["admin"])
    tia = await _trunk_reader(suite, repo)
    assert (await suite.read(tia, repo.b3)).status_code == 200

    out = await suite.ok(bea, repo.b3, join_policy="approval")
    assert (out["classification"], out["inheritance_turned_off"]) == ("standard", True)
    assert (await suite.stored(repo.b3))["inherits_trunk_access"] == inheritance.NO
    assert await suite.refused(tia, repo.b3, repo.trunk)
    assert "inherits_trunk_access" in _fields(await suite.records(repo.b3), "restrictive")
    refused = await suite.call(bea, repo.b3, inherits_trunk_access=True)
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "join_policy")


async def test_a_standard_branch_admin_turns_it_on_and_off_in_one_call(
    suite: Suite, applied: None
) -> None:
    """Fails when turning B1's trunk readers on asks for a preview, is not stored, is not
    recorded as a widening after the write, or leaves a token that names only the trunk
    unable to read B1; and when turning them off is not a restriction after which such a
    token is refused B1 again."""
    repo = await suite.repository("standard", ("approval", "approval", "approval"))
    await suite.grant(repo.b1, "bea", "admin")
    bea = suite.token("bea", [repo.b1], ["admin"])
    tia = await _trunk_reader(suite, repo)
    assert await suite.refused(tia, repo.b1, repo.trunk)

    on = await suite.ok(bea, repo.b1, inherits_trunk_access=True)
    assert (on["inherits_trunk_access"], on["preview"]) == (True, None)
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.YES
    assert "inherits_trunk_access" in _fields(await suite.records(repo.b1), "widening")
    assert (await suite.read(tia, repo.b1)).status_code == 200
    off = await suite.ok(bea, repo.b1, inherits_trunk_access=False)
    assert off["inherits_trunk_access"] is False
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO
    assert "inherits_trunk_access" in _fields(await suite.records(repo.b1), "restrictive")
    assert await suite.refused(tia, repo.b1, repo.trunk)


async def test_a_branch_classified_otherwise_cannot_take_its_trunk_readers(suite: Suite) -> None:
    repo = await suite.repository("standard", ("approval", "approval", "approval"))
    await suite.grant(repo.b1, "bea", "admin")
    bea = suite.token("bea", [repo.b1], ["admin"])
    await suite.ok(bea, repo.b1, classification="restricted")

    refused = await suite.call(bea, repo.b1, inherits_trunk_access=True)
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["why"]) == ("inherit_not_allowed", "classification")
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO


async def _restricted(suite: Suite) -> tuple[Repository, str]:
    """A restricted repository whose B1 alice, an org admin, holds an admin grant on, and
    pat, who is no org admin, too; on T alice is an admin and bob a reader. Answers the
    repository and alice's token."""
    repo = await suite.repository("restricted", ("approval", "approval", "approval"))
    for namespace, subject, role in (
        (repo.trunk, "alice", "admin"),
        (repo.trunk, "bob", "viewer"),
        (repo.b1, "alice", "admin"),
        (repo.b1, "pat", "admin"),
    ):
        await suite.grant(namespace, subject, role)
    return repo, suite.token("alice", [repo.b1], ["admin", "org_admin"])


async def test_a_restricted_branch_takes_its_trunk_readers_through_a_confirmed_preview(
    suite: Suite, applied: None
) -> None:
    """Fails when the dry run writes, counts a holder the branch already has, or lets a
    confirm land after a grant on the trunk changed; when the confirm is not stored,
    recorded as a widening or audited with the count; or when B1 is told apart from a name
    that does not exist by a token that names only the trunk before the confirm, or
    refused to it after."""
    repo, alice = await _restricted(suite)
    bob = suite.token("bob", [repo.trunk], ["viewer"])
    assert await suite.missing(bob, repo.b1)
    dry = await suite.ok(alice, repo.b1, inherits_trunk_access=True, dry_run=True)
    preview = dry["preview"]
    assert (preview["trunk"], preview["direct_grant_holders"]) == (repo.trunk, 1)
    assert len(preview["preview_sha256"]) == 64
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO

    await suite.grant(repo.trunk, "carol", "viewer")
    stale = await suite.call(
        alice, repo.b1, inherits_trunk_access=True, preview_sha256=preview["preview_sha256"]
    )
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_changed"
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO

    fresh = (await suite.ok(alice, repo.b1, inherits_trunk_access=True, dry_run=True))["preview"]
    assert fresh["direct_grant_holders"] == 2
    out = await suite.ok(
        alice, repo.b1, inherits_trunk_access=True, preview_sha256=fresh["preview_sha256"]
    )
    assert (out["inherits_trunk_access"], out["preview"]) == (True, fresh)
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.YES
    assert "inherits_trunk_access" in _fields(await suite.records(repo.b1), "widening")
    assert (await suite.read(bob, repo.b1)).status_code == 200
    # The two dry runs and the confirm; the refused confirm leaves no audit row.
    subjects = await suite.audit(3)
    assert [subject.get("direct_grant_holders") for subject in subjects] == [1, 2, 2]


async def test_only_an_org_admin_with_a_direct_grant_turns_it_on_when_restricted(
    suite: Suite,
) -> None:
    """Fails when a branch admin who is no org admin, an org admin without a grant on the
    branch or a platform admin without one gets a preview; when the org admin's refusal is
    not the restricted gate's, which says nothing of why; or when a caller whose token does
    not name the branch can tell it apart from a name that does not exist."""
    repo, _ = await _restricted(suite)
    asked = {"inherits_trunk_access": True, "dry_run": True}

    pat = suite.token("pat", [repo.b1], ["admin"])
    refused = await suite.call(pat, repo.b1, **asked)
    assert refused.status_code == 403, refused.text[:300]
    assert "org admin" in refused.json()["detail"]["message"]

    olga = suite.token("olga", [repo.trunk], ["admin", "org_admin"])
    hidden = await suite.call(olga, repo.b1, **asked)
    detail = hidden.json()["detail"]
    assert (hidden.status_code, detail["code"], detail["reason"]) == (
        403,
        "AUTH_INSUFFICIENT",
        "NO_REPO_ACCESS",
    ), hidden.text[:300]
    assert "trunk" not in detail["message"]

    ghost = f"code-ghost-{uuid.uuid4().hex[:6]}"
    strangers = (
        suite.token("sam", [f"team-{uuid.uuid4().hex[:6]}"], ["admin"]),
        suite.token("bob", [repo.trunk], ["viewer"]),
        suite.token("mallory", ["*"], ["admin"], org=unique_org("inherit-other")),
    )
    confirm = {"inherits_trunk_access": True, "preview_sha256": "0" * 64}
    for stranger in strangers:
        for body in (asked, confirm):
            hidden = await suite.call(stranger, repo.b1, **body)
            unknown = await suite.call(stranger, ghost, **body)
            assert hidden.status_code == unknown.status_code, (hidden.text, unknown.text)
            assert hidden.text.replace(repo.b1, ghost) == unknown.text

    # A platform admin's `*` claim names the branch, and its role counts as none there.
    root = suite.token("root", ["*"], ["platform_admin"])
    refused = await suite.call(root, repo.b1, **asked)
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["reason"]) == (
        403,
        "AUTH_INSUFFICIENT",
        "NO_REPO_ACCESS",
    ), refused.text[:300]
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO
    assert suite.audits == []


async def test_a_grant_read_that_fails_during_a_confirm_writes_nothing(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm whose preview cannot be read again lands, or answers other
    than a retryable 503."""
    from server.core.errors import BackendUnavailableError
    from server.identity.store import grants

    repo, alice = await _restricted(suite)
    preview = (await suite.ok(alice, repo.b1, inherits_trunk_access=True, dry_run=True))["preview"]
    read: Callable[..., Awaitable[Any]] = grants.active_on

    async def failing(org: str, namespace: str, **k: Any) -> Any:
        if namespace == repo.trunk:
            raise BackendUnavailableError("ClickHouse did not answer")
        return await read(org, namespace, **k)

    monkeypatch.setattr(grants, "active_on", failing)
    r = await suite.call(
        alice, repo.b1, inherits_trunk_access=True, preview_sha256=preview["preview_sha256"]
    )
    assert r.status_code == 503, r.text[:300]
    assert (await suite.stored(repo.b1))["inherits_trunk_access"] == inheritance.NO
    assert "inherits_trunk_access" not in _fields(await suite.records(repo.b1), "widening")
