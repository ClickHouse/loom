"""`POST /v1/admin/revoke_subject` and `GET /v1/admin/revocations`.

A platform admin revokes every token and sign-in session of a subject through
the code `loom revoke-token --subject` runs (`server.auth.subject_revocation`):
the subject's row in the org the request names refuses its tokens there and the
tokens it made there, those tokens are listed revoked as a SCIM deactivation
lists them, the revocation is audited in that org, and a repeat answers the same.
The row also refuses the subject's tokens of no one org, so with auth on it is
written only for a caller every org admits; an end user's key names its org and
is decided there.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import cli
from server.auth import revocation
from server.auth.jwt import TokenError, mint_token, verify_token
from server.core import org_registry
from server.core.ch import current_query_tag
from server.core.errors import BackendUnavailableError, GrantBusyError
from server.identity.app import admin_account_routes, grants
from server.insights.app import admin_routes
from server.settings import settings
from tests.unit.revocation_fakes import revocation_read
from tests.unit.test_admin_listings_keep_to_admitted_orgs import _as_admin, _directory, _refusing
from tests.unit.test_admin_listings_keep_to_admitted_orgs import _client as _client_answering_errors

pytestmark = pytest.mark.usefixtures("stub_model_command")


def _in_acme(subject: str) -> str:
    """The key of `subject`'s revocation in acme, the org most tests revoke in."""
    return revocation.in_org_key("acme", subject)


def _cut_in_acme(subject: str) -> str:
    """The key of `subject`'s cutoff in acme, as an org admin's revocation writes it."""
    return revocation.CUTOFF_PREFIX + _in_acme(subject)


def _token(
    name: str,
    created_by: str,
    *,
    lineage: list[str] | None = None,
    created_at: datetime = datetime(2026, 1, 1),
) -> dict[str, Any]:
    """A loom.service_accounts row: a token `created_by` made, never expiring."""
    return {
        "org": "acme",
        "name": name,
        "sa_subject": f"sa:{name}-abc123",
        "namespaces": ["ns"],
        "roles": ["writer"],
        "ttl_days": 0,
        "created_by": created_by,
        "created_at": created_at,
        "expires_at": None,
        "revoked_at": None,
        "revoked_by": "",
        "version": 1,
        "kind": "mcp",
        "client": "claude-code",
        "inherit_creator_grants": True,
        "ns_roles": '{"ns": "writer"}',
        "lineage": [created_by] if lineage is None else lineage,
        "saves_to": "",
    }


class _Store:
    """loom.revoked_tokens, loom.service_accounts, the session refresh rows of
    loom.oauth_state, the accounts loom.namespaces ties spellings with, and
    loom.audit_log, and an empty connected-account inventory as the revocation
    path uses them."""

    def __init__(self) -> None:
        self.revocations: list[dict[str, Any]] = []
        self.tokens: list[dict[str, Any]] = []
        self.sessions: list[dict[str, Any]] = []
        self.accounts: list[dict[str, Any]] = []  # org, owner_email, contact_email
        self.aliases: list[tuple[str, str]] = []  # verified (person, address) pairs in acme
        self.audits: list[dict[str, Any]] = []
        self.busy_names: set[str] = set()  # a token name whose revoked row cannot be written
        self.directory_down = False
        self.handles_down = False  # whether the read of a name's stored handles fails
        self.orgs = {"acme", "initech", "globex"}  # the orgs a namespace is registered in
        self.orgs_down = False  # whether an org's namespaces cannot be read
        self.directory_orgs: set[str] = set()  # the orgs loom.org_directory holds, any state

    connected = False

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    def revoked(self) -> dict[str, dict[str, Any]]:
        """The newest unexpired row of each key, as under FINAL."""
        newest: dict[str, dict[str, Any]] = {}
        for r in self.revocations:
            if r["jti"] not in newest or r["version"] > newest[r["jti"]]["version"]:
                newest[r["jti"]] = r
        now = datetime.now(UTC).replace(tzinfo=None)
        return {k: r for k, r in newest.items() if r["expires_at"] > now}

    def heads(self) -> dict[str, dict[str, Any]]:
        newest: dict[str, dict[str, Any]] = {}
        for r in self.tokens:
            if r["name"] not in newest or r["version"] >= newest[r["name"]]["version"]:
                newest[r["name"]] = r
        return newest

    def _made_by(self, subs: list[str], org: str | None = None) -> list[dict[str, Any]]:
        """The tokens `subs` made, directly or below, of `org` when given."""
        return [
            r
            for r in self.heads().values()
            if (r["created_by"] in subs or set(r["lineage"]) & set(subs))
            and (org is None or r["org"] == org)
        ]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        p = params or {}
        if "loom.service_accounts" in sql:  # one name, read again under its claim
            live = [r for r in self._made_by(p["subs"]) if r["revoked_at"] is None]
            return next((r for r in live if r["name"] == p["name"]), None)
        if "reason, revoked_by, issued_before" in sql:  # a subject's own row
            return self.revoked().get(p["j"])
        if "FROM loom.namespaces WHERE org = {org:String} LIMIT 1" in sql:  # a known org
            if self.orgs_down:
                raise ConnectionError("ClickHouse is away")
            return {"x": 1} if p["org"] in self.orgs else None
        if "FROM loom.org_directory FINAL WHERE org = {org:String}" in sql:
            return (
                {"org": p["org"], "state": "deleted"} if p["org"] in self.directory_orgs else None
            )
        return revocation_read(self.revocations, sql, params)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        p = params or {}
        # A revocation in one org reads that org's connected accounts, one of every org
        # (an `sa:` name's) every org's.
        in_org = "org = {org:String} AND " if "org" in p and "subjects" in p else ""
        if sql == (
            "SELECT org, subject, kind, connection_id, account_id, workspace_id, "
            "account_email_enc, credential_enc, scopes, active, refresh_id, connected_at, "
            f"disconnected_at, version FROM loom.connected_accounts FINAL WHERE {in_org}"
            "subject IN {subjects:Array(String)} "
            "ORDER BY org, subject, kind LIMIT {limit:UInt64}"
        ):
            assert set(p) == {"subjects", "limit"} | ({"org"} if in_org else set())
            assert isinstance(p["subjects"], list) and p["subjects"]
            assert all(isinstance(subject, str) for subject in p["subjects"])
            assert p["limit"] == settings.knowledge_connected_registry_scan_limit + 1
            return []
        if sql == (
            "SELECT DISTINCT org, subject FROM loom.connected_accounts FINAL "
            f"{'WHERE org = {org:String} ' if p.get('org') else ''}"
            "ORDER BY org, subject LIMIT {limit:UInt64}"
        ):
            assert set(p) == {"org", "limit"}
            assert p["limit"] == settings.knowledge_connected_registry_scan_limit + 1
            return []
        if "loom.revoked_tokens" in sql and "SELECT DISTINCT" in sql:
            return []  # the orgs the rows name: none, so the list below answers every row
        if "loom.revoked_tokens" in sql:  # the refresh, a subject's keys, the list
            keys, since = p.get("keys"), p.get("since")
            rows = [
                r
                for k, r in self.revoked().items()
                if keys is None or k in keys or _in_some_org(k, p)
            ]
            if since is not None:
                rows = [r for r in rows if r["revoked_at"] >= since.replace(tzinfo=None)]
            return rows[: p["lim"]] if "lim" in p else rows
        if "loom.service_accounts" in sql:
            org = p["org"] if "org = {org:String}" in sql else None
            return [{**r, "live": r["revoked_at"] is None} for r in self._made_by(p["subs"], org)]
        if "loom.oauth_state" in sql:  # each live session, by when its newest token was written
            assert p["t"] == "session_refresh"
            now, newest = int(time.time()), {}
            for s in self.sessions:
                in_org = p.get("o") in (None, s.get("org", "acme"))
                if s["subject"] == p["s"] and s["exp"] > now and in_org:
                    newest[s["family"]] = max(newest.get(s["family"], 0), s.get("at", now - 3600))
            return [{"family": f, "at": at} for f, at in sorted(newest.items())]
        if "loom.namespaces" in sql:
            if self.directory_down:
                raise ConnectionError("ClickHouse is away")
            if not p:  # the directory's orgs, which bind nothing: those of the accounts
                return [{"org": org} for org in sorted({a["org"] for a in self.accounts})]
            # No more rows than the statement's LIMIT, as the store answers it.
            limit = re.search(r"LIMIT (\d+)", sql)
            assert limit is not None, sql
            if "sub" not in p:  # the stored handles that are a name in any case, each once
                if self.handles_down:  # as the client raises for a server it cannot reach
                    raise BackendUnavailableError("ClickHouse is away")
                # Both sides folded with lowerUTF8, as `str.lower` folds these names, and the
                # name's Python fold bound too, which here is the same.
                assert (
                    "lowerUTF8(owner_email) IN (lowerUTF8({name:String}), {low:String})" in sql
                ), sql
                assert p["low"] == p["name"].lower(), p
                handles = list(
                    dict.fromkeys(
                        a["owner_email"]
                        for a in self.accounts
                        if a["org"] == p["org"] and a["owner_email"].lower() == p["name"].lower()
                    )
                )
                if "ORDER BY owner_email" in sql:
                    handles.sort()
                return [{"owner_email": h} for h in handles][: int(limit.group(1))]
            sub = p["sub"].lower()  # the spellings tied to a subject, matched in any case
            assert "contact_email != ''" in sql, sql  # an account with an address alone
            named = [
                a
                for a in self.accounts
                if a["org"] == p["org"]
                and a["contact_email"]
                and sub in (a["owner_email"].lower(), a["contact_email"].lower())
            ]
            if "password_hash = ''" in sql:  # the pairs whose email is verified
                named = [a for a in named if a.get("verified", True)]
            if "loom.person_aliases" in sql:
                # The aliases at the subject's address, of it, or of the accounts it ties.
                persons = {sub, *(a["owner_email"] for a in named)}
                named += [
                    {"owner_email": person, "contact_email": address, "alias": 1}
                    for person, address in self.aliases
                    if p["org"] == "acme" and (address == sub or person in persons)
                ]
            if "SELECT DISTINCT" in sql:
                named = [dict(pair) for pair in dict.fromkeys(tuple(a.items()) for a in named)]
            return named[: int(limit.group(1))]
        raise AssertionError(f"unexpected read: {sql}")

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        if table == "loom.revoked_tokens":
            self.revocations.extend(dict(r) for r in rows)
        elif table == "loom.service_accounts":
            if any(r["name"] in self.busy_names for r in rows):
                raise GrantBusyError(f"another change to the token name {rows[0]['name']!r}")
            self.tokens.extend(dict(r) for r in rows)
        elif table == "loom.audit_log":
            self.audits.extend({**r, "subject": json.loads(r["subject"])} for r in rows)
        else:
            raise AssertionError(f"unexpected insert into {table}")


def _in_some_org(key: str, params: dict[str, Any]) -> bool:
    """Whether `key` is a revocation in one org (or its cutoff) of the subject a listing
    names, or of one of the subjects a read takes in every org."""
    if not key.removeprefix(revocation.CUTOFF_PREFIX).startswith(revocation.IN_ORG_PREFIX):
        return False
    subject = key.partition("/")[2]
    return subject == params.get("subject") or subject in params.get("anywhere", ())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from tests.unit.claims_fake import memory_claims

    s = _Store()
    monkeypatch.setattr("server.core.ch.get_client", lambda: s)
    monkeypatch.setattr("server.observability.audit.get_client", lambda: s)
    monkeypatch.setattr("server.auth.local_orgs.get_client", lambda: s)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    memory_claims(monkeypatch)  # the subject's lease, without a lease table
    return s


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    app.include_router(admin_account_routes.org_router)
    return TestClient(app)


def test_a_busy_token_name_does_not_leave_the_login_subject_active(store: _Store) -> None:
    store.accounts.append(
        {"org": "acme", "owner_email": "account-id", "contact_email": "lee@example.com"}
    )
    store.tokens.append(_token("laptop", "lee@example.com"))
    store.busy_names.add("laptop")
    token = mint_token("account-id", "acme", ["ns"], ["platform_admin"])
    with pytest.raises(GrantBusyError):
        _client().post(
            "/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee@example.com"}
        )
    with pytest.raises(TokenError):
        verify_token(token)
    assert {row["subject"]["token_id"] for row in store.audits} == {"lee@example.com", "account-id"}


def test_a_temporary_suspension_does_not_permanently_mark_newer_tokens(store: _Store) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    issued = now - timedelta(minutes=1)
    store.tokens.append(_token("new", "lee", created_at=issued.replace(tzinfo=None)))
    asyncio.run(revocation.revoke("lee", expires_at=now + timedelta(days=1), org="acme"))
    response = _client().post(
        "/v1/admin/revoke_subject",
        json={
            "org": "acme",
            "subject": "lee",
            "issued_before": (now - timedelta(hours=1)).isoformat(),
        },
    )
    assert response.status_code == 200
    assert store.heads()["new"]["revoked_at"] is None
    for row in store.revocations:
        if row["jti"] == _in_acme("lee"):
            row["expires_at"] = now.replace(tzinfo=None) - timedelta(seconds=1)
    revocation._recent.clear()
    asyncio.run(revocation.refresh())
    assert not revocation.is_revoked("lee", issued_at=int(issued.timestamp()), org="acme")


def test_direct_cutoff_writers_cannot_be_overwritten_by_a_weaker_admin_cutoff(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import subject_revocation

    now = datetime.now(UTC).replace(microsecond=0)
    weaker, stronger = now - timedelta(hours=1), now - timedelta(minutes=1)
    stored = revocation.stored

    async def interleave() -> None:
        read, release = asyncio.Event(), asyncio.Event()

        async def paused(key: str) -> Any:
            snapshot = await stored(key)
            if not read.is_set():
                read.set()
                await release.wait()
            return snapshot

        monkeypatch.setattr(revocation, "stored", paused)
        admin = asyncio.create_task(
            subject_revocation.record("sa:bot", org="acme", by="admin", at=weaker)
        )
        await read.wait()
        replacement = asyncio.create_task(
            revocation.cut_off(
                "sa:bot", issued_before=stronger, reason="replacement", revoked_by="admin"
            )
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(admin, replacement)

    asyncio.run(interleave())
    revocation._recent.clear()
    asyncio.run(revocation.refresh())
    assert revocation.is_revoked("sa:bot", issued_at=int((now - timedelta(minutes=30)).timestamp()))
    assert store.revoked()[revocation.CUTOFF_PREFIX + "sa:bot"][
        "issued_before"
    ] == stronger.replace(tzinfo=None)


def _lee_with_tokens_and_sessions(store: _Store) -> None:
    """lee made `laptop`, whose token made `child`; kim made `ci`. lee has a
    live sign-in session, one a logout ended, and one whose refresh token ran
    out; kim has one."""
    store.tokens += [
        _token("laptop", "lee"),
        _token("child", "sa:laptop-abc123", lineage=["lee", "sa:laptop-abc123"]),
        _token("ci", "kim"),
    ]
    later, earlier = int(time.time()) + 86400, int(time.time()) - 60
    store.sessions += [
        {"subject": "lee", "family": "s-live", "exp": later},
        {"subject": "lee", "family": "s-ended", "exp": later},
        {"subject": "lee", "family": "s-lapsed", "exp": earlier},
        {"subject": "kim", "family": "s-kim", "exp": later},
    ]
    asyncio.run(revocation.revoke("s-ended", reason="logout", revoked_by="oauth"))


def test_a_subject_revoked_for_good_takes_its_sessions_and_the_tokens_it_made(
    store: _Store,
) -> None:
    _lee_with_tokens_and_sessions(store)
    lee = mint_token("lee", "acme", ["ns"], ["writer"])  # a sign-in session's token
    laptop = mint_token("sa:laptop-abc123", "acme", ["ns"], ["writer"], creator="lee")
    kim = mint_token("kim", "acme", ["ns"], ["writer"])

    body = {"org": "acme", "subject": "lee", "reason": "offboarded"}
    r = _client().post("/v1/admin/revoke_subject", json=body)

    assert r.status_code == 200, r.text
    out = r.json()
    assert {k: out[k] for k in ("subjects", "org", "reason", "sessions", "tokens")} == {
        "subjects": ["lee"],
        "org": "acme",
        "reason": "offboarded",
        "sessions": 1,  # the live one; the ended and the lapsed are not ended by it
        "tokens": 2,  # laptop, and child below it
    }
    assert out["issued_before"] is None and out["outright"] == ["lee"]
    row = store.revoked()[_in_acme("lee")]
    assert row["issued_before"] is None and row["revoked_by"] == "admin:local"
    assert row["expires_at"] == datetime(2105, 12, 31)  # for good: as long as the table holds it
    for token in (lee, laptop):
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert verify_token(kim).subject == "kim"
    heads = store.heads()
    assert {n for n, t in heads.items() if t["revoked_at"] is not None} == {"laptop", "child"}
    assert {heads[n]["revoked_by"] for n in ("laptop", "child")} == {"admin:local"}
    (audit,) = store.audits
    assert audit["event_type"] == "token.revoked" and audit["org"] == "acme"
    assert audit["actor"] == "admin:local"
    assert {
        k: audit["subject"][k] for k in ("matched_claim", "token_id", "sessions", "tokens")
    } == {
        "matched_claim": "subject",
        "token_id": "lee",
        "sessions": 1,
        "tokens": 2,
    }


def test_a_revocation_is_served_while_its_org_moves(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a cell the middleware classes every route before the route checks the org its
    body names, so `admit_org` serves a revocation while a move lists the org `moving`, as
    the store's fence passes its writes; a route that widens access answers 503."""
    from unittest.mock import AsyncMock

    from server.core import org_move
    from server.core.errors import OrgMovingError
    from server.transport.tenancy_gate import TenancyMiddleware

    monkeypatch.setattr(settings, "cell", "eu-1")
    moving = org_move.Listing("moving", "eu-2", "")
    monkeypatch.setattr(org_registry, "listing", lambda org: moving if org == "acme" else None)
    active = org_registry.RegistryAnswer("active", True)
    monkeypatch.setattr(org_registry, "lookup", AsyncMock(return_value=active))
    app = FastAPI()
    app.add_middleware(TenancyMiddleware)
    app.include_router(admin_account_routes.router)
    app.include_router(admin_account_routes.org_router)
    client = TestClient(app)

    r = client.post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee"})
    assert r.status_code == 200, r.text
    assert _in_acme("lee") in store.revoked()
    link = {"email": "lee@example.com", "org": "acme", "namespace": "ns"}
    with pytest.raises(OrgMovingError):
        client.post("/v1/admin/sso.link", json=link)


def test_a_subjects_revocation_holds_in_the_org_it_names_alone(store: _Store) -> None:
    """initech and acme each hold an account `ida`, two people. Revoking initech's ends
    its tokens, its sign-in and the tokens it made there, and leaves acme's working."""
    store.tokens += [{**_token("ida-laptop", "ida"), "org": "initech"}, _token("ida-ci", "ida")]
    later = int(time.time()) + 86400
    store.sessions += [
        {"subject": "ida", "org": "initech", "family": "s-initech", "exp": later},
        {"subject": "ida", "org": "acme", "family": "s-acme", "exp": later},
    ]
    initech = mint_token("ida", "initech", ["ns"], ["writer"])
    made_there = mint_token("sa:ida-laptop-abc123", "initech", ["ns"], ["writer"], creator="ida")
    acme = mint_token("ida", "acme", ["ns"], ["writer"])
    made_in_acme = mint_token("sa:ida-ci-abc123", "acme", ["ns"], ["writer"], creator="ida")

    r = _client().post("/v1/admin/revoke_subject", json={"org": "initech", "subject": "ida"})

    assert r.status_code == 200, r.text
    assert (r.json()["sessions"], r.json()["tokens"]) == (1, 1)
    for token in (initech, made_there):
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert verify_token(acme).subject == "ida"
    assert verify_token(made_in_acme).creator == "ida"
    now = int(time.time())
    assert asyncio.run(revocation.subjects_revoked(["ida"], issued_at=now, org="initech"))
    assert not asyncio.run(revocation.subjects_revoked(["ida"], issued_at=now, org="acme"))
    heads = store.heads()
    assert heads["ida-laptop"]["revoked_at"] is not None and heads["ida-ci"]["revoked_at"] is None
    # A token of no one org reaches initech too.
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("ida", "*", ["ns"], ["writer"]))


def test_a_cutoff_holds_in_the_org_it_names_alone(store: _Store) -> None:
    issued = int(time.time()) - 600
    initech = mint_token("ida", "initech", ["ns"], ["writer"], issued_at=issued)
    acme = mint_token("ida", "acme", ["ns"], ["writer"], issued_at=issued)
    body = {"org": "initech", "subject": "ida", "issued_before": _at(issued + 60).isoformat()}
    assert _client().post("/v1/admin/revoke_subject", json=body).status_code == 200
    with pytest.raises(TokenError, match="revoked"):
        verify_token(initech)
    assert verify_token(acme).subject == "ida"
    assert verify_token(mint_token("ida", "initech", ["ns"], ["writer"])).org == "initech"


def test_a_revocation_from_before_the_upgrade_still_holds_in_every_org(store: _Store) -> None:
    """A subject's row that names no org was written for every org: it keeps refusing
    the subject's tokens in each, and an org's revocation leaves it as it is."""
    asyncio.run(revocation.revoke("ida", reason="left", revoked_by="cli:root"))
    assert _client().post(
        "/v1/admin/revoke_subject", json={"org": "initech", "subject": "ida"}
    ).json()["outright"] == ["ida"]
    for org in ("initech", "acme"):
        with pytest.raises(TokenError, match="revoked"):
            verify_token(mint_token("ida", org, ["ns"], ["writer"]))
    assert store.revoked()["ida"]["reason"] == "left"


def test_a_repeat_answers_the_same_and_marks_nothing_more(store: _Store) -> None:
    _lee_with_tokens_and_sessions(store)
    c, body = _client(), {"org": "acme", "subject": "lee"}
    first = c.post("/v1/admin/revoke_subject", json=body).json()
    marked, written = len(store.tokens), len(store.revocations)
    again = c.post("/v1/admin/revoke_subject", json=body).json()
    assert again == first and (again["sessions"], again["tokens"]) == (1, 2)
    assert (len(store.tokens), len(store.revocations)) == (marked, written)
    assert store.revoked()[_in_acme("lee")]["issued_before"] is None
    assert [a["event_type"] for a in store.audits] == ["token.revoked"] * 2
    assert [a["subject"]["kept"] for a in store.audits] == [False, True]


def test_a_member_never_revokes_and_only_a_platform_admin_lists(store: _Store, monkeypatch) -> None:
    """An org admin's revocation is the next test's."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    writer = mint_token("lee", "acme", ["lee"], ["writer"])
    org_admin = mint_token("boss", "acme", ["*"], ["org_admin"])
    platform = mint_token("ops", "acme", ["*"], ["platform_admin"])
    c, body = _client(), {"org": "acme", "subject": "kim"}
    assert c.post("/v1/admin/revoke_subject", json=body).status_code == 401
    auth = {"Authorization": f"Bearer {writer}"}
    assert c.post("/v1/admin/revoke_subject", json=body, headers=auth).status_code == 403
    for token in (writer, org_admin):
        auth = {"Authorization": f"Bearer {token}"}
        assert c.get("/v1/admin/revocations", headers=auth).status_code == 403
    assert store.revocations == [] and store.audits == []
    auth = {"Authorization": f"Bearer {platform}"}
    r = c.post("/v1/admin/revoke_subject", json=body, headers=auth)
    assert r.status_code == 200 and store.revoked()[_in_acme("kim")]["revoked_by"] == "admin:ops"
    assert store.audits[0]["actor"] == "admin:ops"
    listed = c.get("/v1/admin/revocations", params={"subject": "kim"}, headers=auth)
    assert [row["jti"] for row in listed.json()["revocations"]] == ["kim"]


def test_an_org_admin_revokes_a_member_of_its_own_org_on_its_own_token(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org admin ends a member's tokens and sessions in its own org without removing
    them, though other orgs exist and refuse it: the revocation holds in its org alone, and
    up to now, so the member's next sign-in works. Fails when an org admin of another org,
    a delegated org admin token, or one revoking a name nobody in its org holds writes
    anything, when the org admin's own revocation is refused, lands outside its org, or is
    outright, which no request lifts."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")

    async def listed_subject(org: str, person: str) -> str | None:
        return person if (org, person) == ("acme", "kim") else None

    monkeypatch.setattr(grants, "listed_subject", listed_subject)
    acme = mint_token("boss", "acme", ["*"], ["org_admin"], is_service_account=False)
    globex = mint_token("gina", "globex", ["*"], ["org_admin"])
    delegated = mint_token("boss", "acme", ["*"], ["org_admin"], creator="boss")
    c, body = _client_answering_errors(), {"org": "acme", "subject": "kim"}
    for token in (globex, delegated):
        r = c.post("/v1/admin/revoke_subject", json=body, headers=_bearer(token))
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    # A revocation also refuses the name's tokens of no one org: an org admin ends them
    # only for a person of its org.
    r = c.post(
        "/v1/admin/revoke_subject", json={"org": "acme", "subject": "ops"}, headers=_bearer(acme)
    )
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["code"] == "RESOURCE_NOT_FOUND"
    assert store.revocations == [] and store.audits == []
    before = mint_token("kim", "acme", ["kim"], ["writer"], issued_at=int(time.time()) - 3600)
    r = c.post("/v1/admin/revoke_subject", json=body, headers=_bearer(acme))
    assert r.status_code == 200, r.text
    assert r.json()["outright"] == [] and r.json()["issued_before"] is not None
    cut = datetime.fromisoformat(r.json()["issued_before"])
    stored = _cut_in_acme("kim")
    assert list(store.revoked()) == [stored]
    # Recorded as the org admin is everywhere in its org, never as an operator.
    assert store.revoked()[stored]["revoked_by"] == "human:boss"
    assert [(a["org"], a["actor"]) for a in store.audits] == [("acme", "human:boss")]
    with pytest.raises(TokenError, match="revoked"):
        verify_token(before)
    # A sign-in at the cutoff mints: ClickHouse says kim is not revoked for it.
    at = int(cut.timestamp())
    assert not asyncio.run(revocation.subjects_revoked(["kim"], issued_at=at, org="acme"))
    assert asyncio.run(revocation.subjects_revoked(["kim"], issued_at=at - 1, org="acme"))


def test_an_org_admin_never_revokes_a_service_account_however_it_is_spelled(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme granted globex's `sa:globex-ci` a role, and the grant read matches a name in any
    case. A revocation of an `sa:` name holds in every org, bots' included, so an org admin
    is refused it in any spelling, and for an address that resolves to one. Fails when
    `SA:globex-ci` reaches the stored grant and writes the deployment-wide revocation."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")

    async def listed_subject(org: str, person: str) -> str | None:
        return "sa:globex-ci" if person.lower() == "sa:globex-ci" else None

    monkeypatch.setattr(grants, "listed_subject", listed_subject)
    store.accounts.append(
        {"org": "acme", "owner_email": "sa:acme-ci", "contact_email": "ci@acme.example"}
    )
    boss = mint_token("boss", "acme", ["*"], ["org_admin"], is_service_account=False)
    c = _client_answering_errors()
    for name in ("sa:globex-ci", "SA:globex-ci", "ci@acme.example"):
        r = c.post(
            "/v1/admin/revoke_subject", json={"org": "acme", "subject": name}, headers=_bearer(boss)
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert store.revocations == [] and store.audits == []


def test_an_org_admin_who_also_wields_platform_admin_revokes_as_its_orgs_org_admin(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token of acme that holds org_admin and wields platform_admin revokes a member of
    acme as acme's org admin, though globex refuses it. Fails when it takes the platform
    path: refused because globex refuses it, or recorded as `admin:boss`."""
    _two_orgs(store, monkeypatch, "globex")

    async def listed_subject(org: str, person: str) -> str | None:
        return person if (org, person) == ("acme", "lee") else None

    monkeypatch.setattr(grants, "listed_subject", listed_subject)
    both = mint_token(
        "boss", "acme", ["*"], ["org_admin", "platform_admin"], is_service_account=False
    )
    body = {"org": "acme", "subject": "lee"}
    r = _client_answering_errors().post(
        "/v1/admin/revoke_subject", json=body, headers=_bearer(both)
    )
    assert r.status_code == 200, r.text
    assert (r.json()["sessions"], r.json()["tokens"]) == (1, 1)  # acme's
    assert store.revoked()[_cut_in_acme("lee")]["revoked_by"] == "human:boss"
    assert [(a["org"], a["actor"]) for a in store.audits] == [("acme", "human:boss")]


def test_an_org_admin_reaches_no_address_only_an_unverified_email_ties(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bob typed alice's address at sign-up and nobody verified it. Fails when an org
    admin's revocation of bob also revokes that address, which would refuse alice's tokens
    of no one org in every org, or when a platform admin's does not, since a revocation
    reaching too far is the safe side for an operator."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")
    _refusing(monkeypatch)
    store.accounts.append(
        {
            "org": "acme",
            "owner_email": "bob",
            "contact_email": "alice@acme.example",
            "verified": False,
        }
    )

    async def listed_subject(org: str, person: str) -> str | None:
        return person if (org, person) == ("acme", "bob") else None

    monkeypatch.setattr(grants, "listed_subject", listed_subject)
    boss = mint_token("boss", "acme", ["*"], ["org_admin"])
    c, body = _client_answering_errors(), {"org": "acme", "subject": "bob"}
    r = c.post("/v1/admin/revoke_subject", json=body, headers=_bearer(boss))
    assert r.status_code == 200, r.text
    assert r.json()["subjects"] == ["bob"]
    assert list(store.revoked()) == [_cut_in_acme("bob")]
    r = c.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert r.status_code == 200, r.text
    assert r.json()["subjects"] == ["bob", "alice@acme.example"]


def test_an_org_admin_never_revokes_a_trusted_caller(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trusted caller's token acts in every org, and a revocation in one org refuses the
    name's tokens of no one org. Fails when an org admin who granted the trusted caller's
    name a role in its own org revokes it, in any case, or writes anything, or when one
    that holds nothing in the org answers 404 instead of 403."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "trusted_callers", "Gateway,relay")
    _directory(monkeypatch, "acme", "globex")

    async def listed_subject(org: str, person: str) -> str | None:
        return person if (org, person.lower()) == ("acme", "gateway") else None

    monkeypatch.setattr(grants, "listed_subject", listed_subject)
    boss = mint_token("boss", "acme", ["*"], ["org_admin"])
    for name in ("gateway", "GATEWAY", "relay"):
        r = _client_answering_errors().post(
            "/v1/admin/revoke_subject",
            json={"org": "acme", "subject": name},
            headers=_bearer(boss),
        )
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert store.revocations == [] and store.audits == []


def test_an_org_admin_naming_an_email_verified_for_two_accounts_is_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kim's password account and a single sign-on account both verified kim@acme.example,
    so either may be the person. Fails when the address picks one account and revokes it,
    or anything is written."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")
    for handle in ("kim", "u-kim-3f2a9c1d"):
        store.accounts.append(
            {"org": "acme", "owner_email": handle, "contact_email": "kim@acme.example"}
        )
    boss = mint_token("boss", "acme", ["*"], ["org_admin"])
    r = _client_answering_errors().post(
        "/v1/admin/revoke_subject",
        json={"org": "acme", "subject": "kim@acme.example"},
        headers=_bearer(boss),
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["reason"] == "ambiguous_email"
    assert store.revocations == [] and store.audits == []


def test_an_org_admin_naming_a_verified_alias_revokes_the_person_who_holds_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kim proved kim@old.example as an alias. The address names kim, so her handle and her
    verified email are revoked with it. Fails when the address is revoked as a person of its
    own, which leaves kim's tokens under her handle working."""
    from server.auth import alias_rows

    async def admitted(org: str, pairs: Any, ch: Any, **_: Any) -> dict[tuple[str, str], str]:
        return {pair: pair[0] for pair in pairs}

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(alias_rows, "admitted", admitted)
    _directory(monkeypatch, "acme", "globex")
    store.accounts.append(
        {"org": "acme", "owner_email": "kim", "contact_email": "kim@acme.example"}
    )
    store.aliases.append(("kim", "kim@old.example"))
    boss = mint_token("boss", "acme", ["*"], ["org_admin"])
    r = _client_answering_errors().post(
        "/v1/admin/revoke_subject",
        json={"org": "acme", "subject": "kim@old.example"},
        headers=_bearer(boss),
    )
    assert r.status_code == 200, r.text
    spelled = ["kim", "kim@acme.example", "kim@old.example"]
    assert r.json()["subjects"] == spelled
    assert sorted(store.revoked()) == sorted(_cut_in_acme(s) for s in spelled)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _two_orgs(store: _Store, monkeypatch: pytest.MonkeyPatch, *refusing: str) -> list[str | None]:
    """Auth on and a namespace directory of `acme` and `globex`, with the orgs of
    `refusing` refusing the caller; the orgs a decision is asked in. `lee` holds a live
    sign-in session in each org and made a token in each, the bot `globex-ci` made
    `deploy` in `globex`, and one revocation is stored: a session a logout ended."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")
    store.tokens += [
        _token("lee-laptop", "lee"),
        {**_token("lee-ci", "lee"), "org": "globex"},
        {**_token("deploy", "sa:globex-ci"), "org": "globex"},
    ]
    later = int(time.time()) + 86400
    store.sessions += [
        {"subject": "lee", "org": "acme", "family": "s-acme", "exp": later},
        {"subject": "lee", "org": "globex", "family": "s-globex", "exp": later},
    ]
    asyncio.run(revocation.revoke("s-ended", reason="logout", revoked_by="oauth"))
    return _refusing(monkeypatch, *refusing)


def _wrote_nothing(store: _Store) -> None:
    """Only the revocation `_two_orgs` stored is there, no token is marked revoked and
    nothing is audited."""
    assert list(store.revoked()) == ["s-ended"]
    assert [t["name"] for t in store.tokens if t["revoked_at"] is not None] == []
    assert store.audits == []


_REFUSED_BY_AN_ORG = (
    "a subject's revocation also refuses its tokens that act in every org, so every org must "
    "admit the caller, and an org refuses the subject this token acts for: send it as a "
    "caller every org admits, or run `loom revoke-token --subject --org` on the host"
)


def test_a_subjects_revocation_is_written_only_for_a_caller_every_org_admits(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subject's revocation and its cutoff are written only for a caller every org
    admits. Fails when a caller one org refuses writes one, when the refusal
    differs by the subject or by `issued_before` or names an org, when a refused call
    stores a row, marks a token or audits, or when a caller every org admits is refused or
    revokes the subject without the spelling the named org's directory pairs with it.
    Fails too when a body that names an org that refuses the caller is answered anything
    but that org's 403, when one that names a suspended org that admits the caller is
    answered anything but 403 `ORG_SUSPENDED` or after another org was asked, or when a
    subject or an instant the route does not take is answered anything but its 422."""
    asked = _two_orgs(store, monkeypatch, "globex")
    bot = mint_token("sa:globex-ci", "globex", ["ns"], ["writer"])
    lee = mint_token("lee", "globex", ["ns"], ["writer"])
    client = _client()
    subjects = ("sa:globex-ci", "lee", "a-subject-nobody-holds", "9f0c2d5e7a1b4c3d")
    bodies = [
        {"org": "acme", "subject": subject, **cutoff}
        for subject in subjects
        for cutoff in ({}, {"issued_before": "2026-01-31T12:00:00Z"})
    ]
    refused = [
        client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin()) for body in bodies
    ]
    assert [r.status_code for r in refused] == [403] * 8
    assert len({r.text for r in refused}) == 1  # one message, whatever the subject
    detail = refused[0].json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", _REFUSED_BY_AN_ORG)
    assert "acme" not in refused[0].text and "globex" not in refused[0].text
    _wrote_nothing(store)
    assert verify_token(bot).subject == "sa:globex-ci" and verify_token(lee).subject == "lee"

    body = {"org": "globex", "subject": "lee"}
    named = client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert named.status_code == 403, named.text
    message = named.json()["detail"]["message"]
    assert message != _REFUSED_BY_AN_ORG and "globex" in message
    _wrote_nothing(store)
    not_taken: tuple[dict[str, str], ...] = (
        {"org": "acme", "subject": ""},
        {"org": "acme", "subject": "lee", "issued_before": "2026-01-31T12:00:00"},
    )
    for body in not_taken:
        answer = client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
        assert answer.status_code == 422, answer.text
        _wrote_nothing(store)

    async def paused_is_suspended() -> dict[str, str]:
        return {"paused": "suspended"}

    monkeypatch.setattr(org_registry, "local_states", paused_is_suspended)
    asked.clear()
    paused = _client_answering_errors().post(
        "/v1/admin/revoke_subject", json={"org": "paused", "subject": "lee"}, headers=_as_admin()
    )
    assert (paused.status_code, paused.json()["detail"]["code"]) == (403, "ORG_SUSPENDED")
    assert asked == [None, "paused"]  # the gate's own check, then the org the body names
    _wrote_nothing(store)

    _refusing(monkeypatch)
    store.accounts.append(
        {"org": "acme", "owner_email": "lee", "contact_email": "lee@acme.example"}
    )
    by_email = mint_token("lee@acme.example", "acme", ["ns"], ["writer"])
    in_acme = mint_token("lee", "acme", ["ns"], ["writer"])
    body = {"org": "acme", "subject": "lee"}
    admitted = client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert admitted.status_code == 200, admitted.text
    assert admitted.json()["subjects"] == ["lee", "lee@acme.example"]
    assert admitted.json()["outright"] == ["lee", "lee@acme.example"]
    assert (admitted.json()["sessions"], admitted.json()["tokens"]) == (1, 1)  # acme's
    assert [(a["org"], a["actor"], a["subject"]["token_id"]) for a in store.audits] == [
        ("acme", "admin:ops", "lee"),
        ("acme", "admin:ops", "lee@acme.example"),
    ]
    for token in (in_acme, by_email):
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert verify_token(lee).org == "globex"  # globex's lee is another account


@pytest.mark.parametrize("unread", ["one decision", "the orgs"])
def test_a_revocation_answers_503_while_it_cannot_tell(
    store: _Store, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when an org's decision or the orgs to ask cannot be read and the subject is
    revoked, the answer is anything but 503 `BACKEND_UNAVAILABLE`, or the answer carries
    the text of what failed."""
    _two_orgs(store, monkeypatch)
    if unread == "one decision":
        _refusing(monkeypatch, unreadable="globex")
    else:

        async def unread_orgs(**_: Any) -> list[str]:
            raise OSError("the statement failed")

        monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", unread_orgs)
    body = {"org": "acme", "subject": "lee"}
    answer = _client_answering_errors().post(
        "/v1/admin/revoke_subject", json=body, headers=_as_admin()
    )
    assert (answer.status_code, answer.json()["detail"]["code"]) == (503, "BACKEND_UNAVAILABLE")
    assert "statement failed" not in answer.text
    assert "provisioning is unavailable" not in answer.text
    _wrote_nothing(store)


def test_an_end_users_revocation_is_decided_in_the_org_its_key_names(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An end user's key, `<org>/user:<id>`, names its org and refuses that org's user
    alone. Fails when another org's decision is asked for it, when an org that admits
    the caller does not revoke its own end user, or when the org the key names refuses
    the caller and the user is revoked."""
    asked = _two_orgs(store, monkeypatch, "globex")
    client = _client()
    body = {"org": "acme", "subject": "acme/user:u-1"}
    admitted = client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert admitted.status_code == 200, admitted.text
    assert asked == [None, "acme"]  # the gate's own check, then the org the body names
    assert sorted(store.revoked()) == ["acme/user:u-1", "s-ended"]
    assert [a["org"] for a in store.audits] == ["acme"]

    body = {"org": "globex", "subject": "globex/user:u-1"}
    refused = client.post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert refused.status_code == 403 and "org 'globex'" in refused.text
    assert sorted(store.revoked()) == ["acme/user:u-1", "s-ended"]


@pytest.mark.parametrize("cutoff", [False, True])
def test_an_end_users_key_is_revoked_alone(
    store: _Store, monkeypatch: pytest.MonkeyPatch, cutoff: bool
) -> None:
    """An end user's key is decided in its org alone, so no other subject is revoked with
    it. Fails when a subject the named org's directory pairs with the key, which names no
    org, gets a row with it, outright or with `issued_before`, or when the key's cutoff
    is stored under another key than the key's own cutoff key."""
    asked = _two_orgs(store, monkeypatch, "globex")
    key = "acme/user:u-1@acme.example"
    store.accounts.append({"org": "acme", "owner_email": "lee", "contact_email": key})
    lee = mint_token("lee", "globex", ["ns"], ["writer"], issued_at=int(time.time()) - 3600)
    body = {"org": "acme", "subject": key}
    if cutoff:
        body["issued_before"] = _at(int(time.time()) - 600).isoformat()
    answer = _client().post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert answer.status_code == 200, answer.text
    assert asked == [None, "acme"]
    stored = revocation.CUTOFF_PREFIX + key if cutoff else key
    assert (answer.json()["subjects"], answer.json()["outright"]) == (
        [key],
        [] if cutoff else [key],
    )
    assert (answer.json()["issued_before"] is not None) is cutoff
    assert (answer.json()["sessions"], answer.json()["tokens"]) == (0, 0)
    assert sorted(store.revoked()) == sorted([stored, "s-ended"])
    assert (store.revoked()[stored]["issued_before"] is not None) is cutoff
    assert [t["name"] for t in store.tokens if t["revoked_at"] is not None] == []
    assert [(a["org"], a["subject"]["token_id"]) for a in store.audits] == [("acme", key)]
    assert verify_token(lee).subject == "lee"


@pytest.mark.parametrize("subject", ["user:u-1", "globex/user:u-1"])
def test_a_body_that_revokes_no_token_is_refused_before_any_other_org_is_asked(
    store: _Store, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    """Fails when a body that revokes no token, a grant principal or an end user's key
    of another org than the one the body names, is answered anything but its 422, or
    when an org other than the one the body names is asked its decision first."""
    asked = _two_orgs(store, monkeypatch, "globex")
    body = {"org": "acme", "subject": subject}
    answer = _client().post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert asked == [None, "acme"]
    _wrote_nothing(store)


def test_the_orgs_of_the_directory_are_read_under_the_routes_query_tag(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the route reads the orgs of the namespace directory under no query tag,
    or under another route's."""
    _two_orgs(store, monkeypatch)
    tags: list[str] = []

    async def directory_orgs(**_: Any) -> list[str]:
        tags.append(current_query_tag())
        return ["acme", "globex"]

    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", directory_orgs)
    body = {"org": "acme", "subject": "lee"}
    answer = _client().post("/v1/admin/revoke_subject", json=body, headers=_as_admin())
    assert answer.status_code == 200, answer.text
    assert tags == ["admin.revoke_subject"]


@pytest.mark.parametrize(
    "body",
    [
        {"org": "acme", "subject": "user:u-1"},  # a grant principal: no token's sub
        {"org": "acme", "subject": "everyone"},
        {"org": "acme", "subject": "acme/User:u-1"},  # an end user's key is lowercase
        {"org": "acme", "subject": "other/user:u-1"},  # another org's end user
        {"org": "acme", "subject": "  "},
        {"org": "acme", "subject": "a\x00b"},
        {"org": "*", "subject": "lee"},
        {"org": "", "subject": "lee"},
        {"org": "acme", "subjects": "lee"},  # a misspelled field
        {"org": "acme", "subject": "lee", "expires_at": "2027-01-01T00:00:00Z"},
        {"org": "acme", "subject": "lee", "issued_before": "2026-01-31T12:00:00"},  # no offset
        {"org": "acme", "subject": "lee", "issued_before": "yesterday"},
    ],
)
def test_a_revocation_that_would_cut_off_no_one_writes_nothing(
    store: _Store, body: dict[str, Any]
) -> None:
    r = _client().post("/v1/admin/revoke_subject", json=body)
    assert r.status_code == 422, r.text
    assert store.revocations == [] and store.audits == []


def test_an_end_user_is_revoked_in_their_own_org(store: _Store) -> None:
    body = {"org": "acme", "subject": "acme/user:u-1"}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()
    assert (out["sessions"], out["tokens"]) == (0, 0)
    assert "acme/user:u-1" in store.revoked()
    assert store.audits[0]["org"] == "acme"


def test_an_email_reaches_the_login_handle_its_account_signs_in_with(store: _Store) -> None:
    """A control plane knows the person's email; their sign-in tokens carry the
    handle of the account an SSO sign-in with it made, which is revoked too."""
    store.accounts.append(
        {"org": "acme", "owner_email": "u-lee-1a2b", "contact_email": "lee@acme.io"}
    )
    store.tokens.append(_token("laptop", "u-lee-1a2b"))
    store.sessions.append(
        {"subject": "u-lee-1a2b", "org": "acme", "family": "s-1", "exp": int(time.time()) + 3600}
    )
    signed_in = mint_token("u-lee-1a2b", "acme", ["u-lee-1a2b"], ["admin"])
    by_email = mint_token("lee@acme.io", "acme", ["u-lee-1a2b"], ["writer"])

    body = {"org": "acme", "subject": "lee@acme.io"}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()

    assert out["subjects"] == ["lee@acme.io", "u-lee-1a2b"]
    assert (out["sessions"], out["tokens"]) == (1, 1)
    for token in (signed_in, by_email):
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert [a["subject"]["token_id"] for a in store.audits] == ["lee@acme.io", "u-lee-1a2b"]
    assert {a["org"] for a in store.audits} == {"acme"}
    # Only the org named resolves spellings: elsewhere the email stands alone.
    store.orgs.add("other")
    other = _client().post("/v1/admin/revoke_subject", json={**body, "org": "other"}).json()
    assert other["subjects"] == ["lee@acme.io"]


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def test_a_cutoff_ends_what_came_before_it_and_lets_a_later_sign_in_live(store: _Store) -> None:
    """A platform's deprovisioning passes `issued_before`: everything the person
    held before it is refused for good, a sign-in after it (a re-invitation)
    works, and the login handle the email signs in with is covered as the email is."""
    store.accounts.append(
        {"org": "acme", "owner_email": "u-lee-1a2b", "contact_email": "lee@acme.io"}
    )
    now = int(time.time())
    t = now - 600  # for ten minutes ago, so tokens made after it exist already
    cut = t + 1 + revocation.CLOCK_SKEW_S  # its second, and a replica clock running ahead
    store.tokens += [
        _token("old", "u-lee-1a2b", created_at=_at(t - 60).replace(tzinfo=None)),
        _token("new", "u-lee-1a2b", created_at=_at(cut + 60).replace(tzinfo=None)),
    ]
    store.sessions += [
        {"subject": "u-lee-1a2b", "family": "s-old", "exp": now + 86400, "at": t - 60},
        {"subject": "u-lee-1a2b", "family": "s-new", "exp": now + 86400, "at": cut + 60},
    ]
    spellings = ("u-lee-1a2b", "lee@acme.io")
    before = [mint_token(s, "acme", ["ns"], ["writer"], issued_at=t - 60) for s in spellings]
    after = [mint_token(s, "acme", ["ns"], ["writer"], issued_at=cut + 60) for s in spellings]

    body = {"org": "acme", "subject": "lee@acme.io", "issued_before": _at(t).isoformat()}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()

    assert out["subjects"] == ["lee@acme.io", "u-lee-1a2b"] and out["outright"] == []
    assert datetime.fromisoformat(out["issued_before"]) == _at(cut)
    assert (out["sessions"], out["tokens"]) == (1, 1)  # the session refreshed since lives on
    for token in before:
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert [verify_token(token).subject for token in after] == list(spellings)
    # A sign-in mints only once ClickHouse says the subject is not revoked for it.
    signs_in = revocation.subjects_revoked(list(spellings), issued_at=cut, org="acme")
    assert not asyncio.run(signs_in)
    assert asyncio.run(revocation.subjects_revoked(["u-lee-1a2b"], issued_at=cut - 1, org="acme"))
    heads = store.heads()
    assert heads["old"]["revoked_at"] is not None and heads["new"]["revoked_at"] is None
    recorded = [datetime.fromisoformat(a["subject"]["issued_before"]) for a in store.audits]
    assert recorded == [_at(cut).replace(tzinfo=None)] * 2  # naive UTC, as the row keeps it


def test_a_cutoff_never_lifts_an_outright_revocation(store: _Store) -> None:
    c = _client()
    c.post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee"})  # a ban
    ban = store.revoked()[_in_acme("lee")]
    body = {"org": "acme", "subject": "lee", "issued_before": _at(int(time.time())).isoformat()}
    out = c.post("/v1/admin/revoke_subject", json=body).json()
    assert out["outright"] == ["lee"] and store.revoked()[_in_acme("lee")] == ban  # untouched
    assert revocation.CUTOFF_PREFIX + _in_acme("lee") in store.revoked()  # recorded beside it
    with pytest.raises(TokenError, match="revoked"):  # minted after the cutoff: still refused
        verify_token(mint_token("lee", "acme", ["ns"], ["writer"]))


def test_a_later_cutoff_stays_and_a_repeat_writes_nothing_more(store: _Store) -> None:
    c, now = _client(), int(time.time())
    late = {"org": "acme", "subject": "lee", "issued_before": _at(now - 60).isoformat()}
    first = c.post("/v1/admin/revoke_subject", json=late).json()
    written = len(store.revocations)
    assert c.post("/v1/admin/revoke_subject", json=late).json() == first
    early = {**late, "issued_before": _at(now - 3600).isoformat()}  # a retry sent long ago
    answer = c.post("/v1/admin/revoke_subject", json=early).json()
    assert len(store.revocations) == written
    cut = now - 60 + 1 + revocation.CLOCK_SKEW_S
    assert datetime.fromisoformat(answer["issued_before"]) == _at(cut)  # the one in force
    # Still refused up to the later one.
    assert revocation.is_revoked("lee", issued_at=cut - 1, org="acme")
    assert not revocation.is_revoked("lee", issued_at=cut, org="acme")
    assert not revocation.is_revoked("lee", issued_at=cut - 1, org="globex")


def test_a_time_boxed_revocation_holds_until_it_lapses_and_the_cutoff_after(
    store: _Store,
) -> None:
    """A suspension (`loom revoke-token --expires-at`) refuses every token of the
    subject until it lapses; a cutoff the request adds never shortens it, and
    holds once it has lapsed."""
    lapses = datetime.now(UTC) + timedelta(days=1)
    asyncio.run(
        revocation.revoke(
            "lee", expires_at=lapses, reason="paused", revoked_by="cli:op", org="acme"
        )
    )
    now = int(time.time())
    t = now - 600
    cut = t + 1 + revocation.CLOCK_SKEW_S
    body = {"org": "acme", "subject": "lee", "issued_before": _at(t).isoformat()}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()
    assert out["outright"] == ["lee"]  # the suspension is in force
    assert store.revoked()[_in_acme("lee")]["expires_at"] == lapses.replace(tzinfo=None)
    after = mint_token("lee", "acme", ["ns"], ["writer"], issued_at=cut + 60)
    before = mint_token("lee", "acme", ["ns"], ["writer"], issued_at=t - 60)
    with pytest.raises(TokenError, match="revoked"):
        verify_token(after)  # refused while the suspension lasts
    for r in store.revocations:  # the day goes by: the suspension lapses
        if r["jti"] == _in_acme("lee"):
            r["expires_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    revocation._recent.clear()  # by then this process has long let go of its own write
    asyncio.run(revocation.refresh())
    assert verify_token(after).subject == "lee"
    with pytest.raises(TokenError, match="revoked"):
        verify_token(before)  # the cutoff holds after it


def test_an_instant_ahead_of_the_server_counts_as_now(store: _Store) -> None:
    """A caller's clock running ahead never sets a cutoff that refuses the
    subject's next sign-ins, nor is refused: the cutoff is now, on any replica."""
    ahead = datetime.now(UTC) + timedelta(days=365)
    body = {"org": "acme", "subject": "lee", "issued_before": ahead.isoformat()}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()
    applied = datetime.fromisoformat(out["issued_before"])
    soon = datetime.now(UTC) + timedelta(seconds=2 + revocation.CLOCK_SKEW_S)
    assert applied <= soon and out["outright"] == []


def test_a_revocation_of_a_subject_another_is_changing_is_refused(store, monkeypatch) -> None:
    from server.core import leases

    async def taken(name: str, **_: Any) -> None:
        return None  # another holder keeps the subject's lease

    monkeypatch.setattr(leases, "take", taken)
    with pytest.raises(GrantBusyError, match="retry"):
        _client().post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee"})
    assert store.revocations == []


def test_an_email_in_any_case_reaches_its_spellings_as_stored(store: _Store) -> None:
    """A revocation matches a token's subject exactly: the address as sent, its
    lower case (how accounts keep it) and the handle are all revoked."""
    store.accounts.append(
        {"org": "acme", "owner_email": "u-lee-1a2b", "contact_email": "lee@acme.io"}
    )
    body = {"org": "acme", "subject": "Lee@Acme.io"}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()
    assert out["subjects"] == ["Lee@Acme.io", "lee@acme.io", "u-lee-1a2b"]
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("lee@acme.io", "acme", ["ns"], ["writer"]))


# The revocation key of the end user `user:u-1@acme.example` of org `acme`, and the
# subject of a personal token named `ci@corp.example`.
_SUBJECT_KEYS = ["acme/user:u-1@acme.example", "sa:ci@corp.example-0a1b2c"]


@pytest.mark.parametrize("key", _SUBJECT_KEYS)
def test_a_stored_address_that_spells_a_subject_key_is_no_spelling(store: _Store, key: str) -> None:
    """An account's stored address that spells an end user's revocation key or a service
    account's subject is no spelling of the account's owner, and the key is no account's
    address."""
    from server.auth import aliases

    store.accounts.append({"org": "team", "owner_email": "person", "contact_email": key})
    assert asyncio.run(aliases.verified_spellings("team", "person")) == ["person"]
    assert asyncio.run(aliases.spellings("team", "person")) == ["person"]
    assert asyncio.run(aliases.spellings("team", key)) == [key]
    assert asyncio.run(aliases.verified_owner("team", key)) is None
    assert asyncio.run(aliases.login_handle("team", key)) == key
    assert asyncio.run(aliases.verified_tie("team", key)) == ([key], False)


@pytest.mark.parametrize("key", _SUBJECT_KEYS)
def test_revoking_an_owner_writes_no_key_its_stored_address_spells(store: _Store, key: str) -> None:
    """Revoking an account's owner with its spellings writes the owner alone: the key
    its stored address spells is not revoked."""
    from server.auth import subject_revocation

    store.accounts.append({"org": "team", "owner_email": "person", "contact_email": key})
    done = asyncio.run(subject_revocation.revoke_in_org("team", "person", by="admin:ops"))
    assert [subject for subject, _ in done] == ["person"]
    assert sorted(store.revoked()) == [revocation.in_org_key("team", "person")]
    assert revocation.is_revoked("person", org="team")
    assert not revocation.is_revoked(key, org="team")
    assert [a["subject"]["token_id"] for a in store.audits] == ["person"]


def test_a_revocation_reaches_every_account_that_names_its_subject(store: _Store) -> None:
    """Fails when a revocation is recorded under the spellings of `TIE_ROWS` of the
    accounts that name its subject: one account more than that bound names one address,
    each under its own handle, and the address and every handle hold a revocation row,
    which the token check reads by exact key."""
    from server.auth import aliases, subject_revocation

    handles = [f"u-lee-{i}" for i in range(aliases.TIE_ROWS + 1)]
    store.accounts += [
        {"org": "acme", "owner_email": h, "contact_email": "lee@acme.io"} for h in handles
    ]
    done = asyncio.run(subject_revocation.revoke_in_org("acme", "lee@acme.io", by="admin:ops"))
    assert [subject for subject, _ in done] == ["lee@acme.io", *handles]
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in ("lee@acme.io", *handles))
    assert all(revocation.revoked_in(h, "acme", issued_at=None) for h in handles)
    assert [a["subject"]["token_id"] for a in store.audits] == ["lee@acme.io", *handles]


def test_a_stored_handle_in_another_case_with_no_address_is_revoked_as_stored(
    store: _Store,
) -> None:
    """Fails when a revocation within the bound of the spellings read records the subject
    alone where the directory stores its handle in another case with no address: no pair
    holds such a handle, a token carries the handle as stored and the token check reads
    a revocation by exact subject. The subject as sent and the handle as stored hold a
    row and an audit each, and a token of the stored handle is refused."""
    store.accounts.append({"org": "acme", "owner_email": "Lee", "contact_email": ""})
    store.accounts.append({"org": "initech", "owner_email": "LEE", "contact_email": ""})
    body = {"org": "acme", "subject": "lee"}
    out = _client().post("/v1/admin/revoke_subject", json=body).json()
    assert out["subjects"] == ["lee", "Lee"]
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in ("lee", "Lee"))
    assert [a["subject"]["token_id"] for a in store.audits] == ["lee", "Lee"]
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("Lee", "acme", ["ns"], ["writer"]))
    assert verify_token(mint_token("LEE", "initech", ["ns"], ["writer"])).subject == "LEE"


def test_a_stored_handle_the_pairs_hold_too_is_recorded_once(store: _Store) -> None:
    """Fails when a stored handle that is the subject in another case and stands in a
    pair of handle and address is recorded twice: once by the spellings read and once
    by the read of the stored handles. Each spelling holds one row and one audit."""
    from server.auth import subject_revocation

    store.accounts.append({"org": "acme", "owner_email": "Lee", "contact_email": "lee@acme.io"})
    done = asyncio.run(subject_revocation.revoke_in_org("acme", "lee", by="admin:ops"))
    reached = ["lee", "Lee", "lee@acme.io"]
    assert [subject for subject, _ in done] == reached
    assert [r["jti"] for r in store.revocations] == [_in_acme(s) for s in reached]
    assert [a["subject"]["token_id"] for a in store.audits] == reached


def test_a_subject_with_one_spelling_reads_no_stored_handle(store: _Store) -> None:
    """Fails when a revocation of a subject that has one spelling (a service account's)
    reads the stored handles: it is revoked by its name alone, whatever handle the
    directory stores in another case."""
    from server.auth import subject_revocation

    store.accounts.append({"org": "acme", "owner_email": "SA:Bot-0a1b2c", "contact_email": ""})
    done = asyncio.run(subject_revocation.revoke_in_org("acme", "sa:bot-0a1b2c", by="admin:ops"))
    assert [subject for subject, _ in done] == ["sa:bot-0a1b2c"]
    assert [a["subject"]["token_id"] for a in store.audits] == ["sa:bot-0a1b2c"]


def _handles_past_their_read(store: _Store, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One stored handle more than the read of a subject's handles takes, here two, is
    `lee` in another case, none with an address: the handles as that read orders them."""
    from server.auth import aliases

    monkeypatch.setattr(aliases, "WHOLE_TIE_ROWS", 2)
    handles = ["lEE", "Lee", "LEE"]
    store.accounts += [{"org": "acme", "owner_email": h, "contact_email": ""} for h in handles]
    return sorted(handles)


def test_a_subject_more_stored_handles_are_than_the_read_takes_is_revoked_in_part(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revocation whose subject more stored handles are in another case than
    one read takes returns as a whole one, records a handle past the bound, or records
    them in the store's order: the subject and the first handles in sort order hold a
    row and an audit each, the handle past the bound holds none, and the call raises,
    naming what it recorded."""
    from server.auth import aliases, subject_revocation

    first, second, beyond = _handles_past_their_read(store, monkeypatch)
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", "lee", by="admin:ops"))
    reached = ["lee", first, second]
    assert (first, second, beyond) == ("LEE", "Lee", "lEE")
    assert list(over.value.revoked) == reached
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in reached)
    assert [a["subject"]["token_id"] for a in store.audits] == reached
    assert not revocation.revoked_in(beyond, "acme", issued_at=None)


def test_the_route_refuses_a_subject_more_stored_handles_are_than_the_read_takes(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the route answers such a subject with anything but 409
    `PRECONDITION_FAILED` and its reason, or when the answer does not say the bound of
    the stored handles, what is revoked and what to send next."""
    _, _, beyond = _handles_past_their_read(store, monkeypatch)
    body = {"org": "acme", "subject": "lee"}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"]) == (409, "PRECONDITION_FAILED")
    assert detail["reason"] == "too_many_spellings"
    assert "as many stored handles are the subject in another letter case" in detail["message"]
    assert "under the spellings in `subjects`" in detail["message"]
    assert "by its exact spelling" in detail["message"]
    assert detail["subjects"] == ["lee", "LEE", "Lee"]
    # The request for the handle left out records it, as the answer says to send.
    again = _client_answering_errors().post(
        "/v1/admin/revoke_subject", json={"org": "acme", "subject": beyond}
    )
    assert again.json()["detail"]["subjects"] == [beyond, "LEE", "Lee"]
    assert revocation.revoked_in(beyond, "acme", issued_at=None)


def _named_past_the_whole_read(store: _Store) -> None:
    """One pair more than the whole read of a tie takes names the address `lee@acme.io`,
    each under its own handle, and as many name the handle `u-lee`, each with its own
    address: every one a pair whose email is not verified."""
    from server.auth import aliases

    count = aliases.WHOLE_TIE_ROWS + 1
    store.accounts += [
        {
            "org": "acme",
            "owner_email": f"u-lee-{i:04}",
            "contact_email": "lee@acme.io",
            "verified": False,
        }
        for i in range(count)
    ]
    store.accounts += [
        {
            "org": "acme",
            "owner_email": "u-lee",
            "contact_email": f"lee-{i:04}@acme.io",
            "verified": False,
        }
        for i in range(count)
    ]


@pytest.mark.parametrize(
    ("subject", "written"),
    [
        ("Lee@Acme.io", ["Lee@Acme.io", "lee@acme.io"]),
        ("lee@acme.io", ["lee@acme.io"]),
    ],
)
def test_a_subject_more_pairs_name_than_the_read_takes_is_revoked_as_written(
    store: _Store, subject: str, written: list[str]
) -> None:
    """Fails when a revocation whose subject more pairs name than one read takes records
    nothing, records a spelling only an unverified pair ties, or returns: the subject as
    written, and an email's lower case, hold a row and an audit each, once when they are
    equal, the token check refuses them, no spelling the directory pairs with the subject
    unverified holds a row, and the call raises, naming what it recorded."""
    from server.auth import aliases, subject_revocation

    _named_past_the_whole_read(store)
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", subject, by="admin:ops"))
    assert list(over.value.revoked) == written == aliases.written_spellings(subject)
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in written)
    assert [a["subject"]["token_id"] for a in store.audits] == written
    assert all(revocation.revoked_in(s, "acme", issued_at=None) for s in written)
    assert not revocation.revoked_in("u-lee-0000", "acme", issued_at=None)
    assert not revocation.revoked_in("lee-0000@acme.io", "acme", issued_at=None)


def test_a_subject_past_the_read_still_reaches_the_handles_stored_in_another_case(
    store: _Store,
) -> None:
    """Fails when a revocation whose subject more pairs name than one read takes leaves
    out a stored handle that is the subject in another case, where no pair of that handle
    is verified: the subject as written and each such handle as stored hold a row and an
    audit each, the token check refuses a token of the stored handle, and no address the
    directory pairs with the handle unverified holds a row."""
    from server.auth import aliases, subject_revocation

    _named_past_the_whole_read(store)
    upper = {"owner_email": "U-LEE", "contact_email": "lee-upper@acme.io", "verified": False}
    store.accounts.append({"org": "acme", **upper})
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", "U-Lee", by="admin:ops"))
    reached = ["U-Lee", "U-LEE", "u-lee"]
    assert list(over.value.revoked) == reached
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in reached)
    assert [a["subject"]["token_id"] for a in store.audits] == reached
    assert all(revocation.revoked_in(s, "acme", issued_at=None) for s in reached)
    assert not revocation.revoked_in("lee-0000@acme.io", "acme", issued_at=None)
    assert not revocation.revoked_in("lee-upper@acme.io", "acme", issued_at=None)


def test_a_subject_past_the_read_still_reaches_the_accounts_that_verified_it(
    store: _Store,
) -> None:
    """Fails when a revocation whose subject more pairs name than one read takes leaves
    out the account that holds the subject as its verified email, records a spelling only
    an unverified pair ties, or raises without naming what it recorded."""
    from server.auth import aliases, subject_revocation

    store.accounts.append(
        {"org": "acme", "owner_email": "u-lee-sso", "contact_email": "lee@acme.io"}
    )
    _named_past_the_whole_read(store)
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", "Lee@Acme.io", by="admin:ops"))
    reached = ["Lee@Acme.io", "lee@acme.io", "u-lee-sso"]
    assert list(over.value.revoked) == reached
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in reached)
    assert [a["subject"]["token_id"] for a in store.audits] == reached
    assert revocation.revoked_in("u-lee-sso", "acme", issued_at=None)
    assert not revocation.revoked_in("u-lee-0000", "acme", issued_at=None)


@pytest.mark.parametrize(
    ("subject", "account", "reached"),
    [
        (
            "lee@acme.io",
            {"owner_email": "Lee@Acme.io", "contact_email": "lee@acme.io"},
            ["lee@acme.io", "Lee@Acme.io"],
        ),
        (
            "U-Lee",
            {"owner_email": "u-lee", "contact_email": "lee-sso@acme.io"},
            ["U-Lee", "lee-sso@acme.io", "u-lee"],
        ),
    ],
)
def test_a_subject_past_the_read_reaches_a_verified_account_as_it_is_stored(
    store: _Store, subject: str, account: dict[str, str], reached: list[str]
) -> None:
    """Fails when a revocation whose subject more pairs name than one read takes leaves
    out a spelling of a verified account that equals the subject in another case: the
    token check reads a revocation by the exact subject, and the account's tokens carry
    the spelling it stores."""
    from server.auth import aliases, subject_revocation

    store.accounts.append({"org": "acme", **account})
    _named_past_the_whole_read(store)
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", subject, by="admin:ops"))
    assert list(over.value.revoked) == reached
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in reached)
    assert all(revocation.revoked_in(s, "acme", issued_at=None) for s in reached)


def test_a_subject_past_the_read_reaches_every_account_that_verified_it(
    store: _Store,
) -> None:
    """Fails when a revocation whose subject more pairs name than one read takes reaches
    the verified accounts through a read of `TIE_ROWS` of them: each one holds a row."""
    from server.auth import aliases, subject_revocation

    handles = [f"u-lee-sso-{i:02}" for i in range(aliases.TIE_ROWS + 4)]
    store.accounts += [
        {"org": "acme", "owner_email": h, "contact_email": "lee@acme.io"} for h in handles
    ]
    _named_past_the_whole_read(store)
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", "lee@acme.io", by="admin:ops"))
    assert list(over.value.revoked) == ["lee@acme.io", *handles]
    assert all(revocation.revoked_in(h, "acme", issued_at=None) for h in handles)
    assert not revocation.revoked_in("u-lee-0000", "acme", issued_at=None)


def test_a_subject_more_verified_pairs_name_than_the_read_takes_is_revoked_as_written(
    store: _Store,
) -> None:
    """Fails when a revocation whose subject more verified pairs name than one read takes
    records a part of them or nothing: the subject as written holds a row, no handle
    does, and the call raises, naming what it recorded."""
    from server.auth import aliases, subject_revocation

    store.accounts += [
        {"org": "acme", "owner_email": f"u-lee-sso-{i:04}", "contact_email": "lee@acme.io"}
        for i in range(aliases.WHOLE_TIE_ROWS + 1)
    ]
    with pytest.raises(aliases.TooManySpellings) as over:
        asyncio.run(subject_revocation.revoke_in_org("acme", "Lee@Acme.io", by="admin:ops"))
    written = ["Lee@Acme.io", "lee@acme.io"]
    assert list(over.value.revoked) == written
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in written)
    assert not revocation.revoked_in("u-lee-sso-0000", "acme", issued_at=None)


def test_a_cutoff_past_the_read_ends_what_came_before_it_under_what_is_reached(
    store: _Store,
) -> None:
    """Fails when a revocation with `issued_before` whose subject more pairs name than
    one read takes records no cutoff, an outright revocation, or a cutoff under a
    spelling only an unverified pair ties: the call a session-revoked event makes."""
    store.accounts.append(
        {"org": "acme", "owner_email": "u-lee-sso", "contact_email": "lee@acme.io"}
    )
    _named_past_the_whole_read(store)
    t = int(time.time()) - 600
    cut = t + 1 + revocation.CLOCK_SKEW_S
    reached = ["lee@acme.io", "u-lee-sso"]
    before = [mint_token(s, "acme", ["ns"], ["writer"], issued_at=t - 60) for s in reached]
    after = [mint_token(s, "acme", ["ns"], ["writer"], issued_at=cut + 60) for s in reached]
    unreached = mint_token("u-lee-0000", "acme", ["ns"], ["writer"], issued_at=t - 60)

    body = {"org": "acme", "subject": "lee@acme.io", "issued_before": _at(t).isoformat()}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)

    detail = answer.json()["detail"]
    assert (answer.status_code, detail["reason"]) == (409, "too_many_spellings")
    assert detail["subjects"] == reached
    for token in before:
        with pytest.raises(TokenError, match="revoked"):
            verify_token(token)
    assert [verify_token(token).subject for token in after] == reached
    assert verify_token(unreached).subject == "u-lee-0000"
    recorded = [datetime.fromisoformat(a["subject"]["issued_before"]) for a in store.audits]
    assert recorded == [_at(cut).replace(tzinfo=None)] * 2


def test_a_failed_record_past_the_read_is_raised_in_place_of_the_bound(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revocation past the bound whose write of one spelling fails raises
    the bound's error, which names what was revoked, in place of the write's, or drops
    the spelling it did record."""
    from server.auth import subject_revocation

    _named_past_the_whole_read(store)
    insert = store.insert

    async def fail_lower_case(table: str, rows: list[dict[str, Any]], **kwargs: Any) -> None:
        if table == "loom.revoked_tokens" and any(
            r["jti"] == _in_acme("lee@acme.io") for r in rows
        ):
            raise ConnectionError("revocation write unavailable")
        await insert(table, rows, **kwargs)

    monkeypatch.setattr(store, "insert", fail_lower_case)
    with pytest.raises(ConnectionError):
        asyncio.run(subject_revocation.revoke_in_org("acme", "Lee@Acme.io", by="admin:ops"))
    assert set(store.revoked()) == {_in_acme("Lee@Acme.io")}
    assert [row["subject"]["token_id"] for row in store.audits] == ["Lee@Acme.io"]


def test_the_route_refuses_a_subject_more_pairs_name_than_the_read_takes(store: _Store) -> None:
    """Fails when the route answers such a subject with anything but 409
    `PRECONDITION_FAILED` and its reason, when the answer does not say the bound, what
    is revoked and what to send next, or when a token of the subject as written still
    verifies."""
    from server.auth import aliases

    _named_past_the_whole_read(store)
    body = {"org": "acme", "subject": "Lee@Acme.io"}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"]) == (409, "PRECONDITION_FAILED")
    assert detail["retryable"] is False
    assert f"more than {aliases.WHOLE_TIE_ROWS:,} pairs" in detail["message"]
    assert "under the spellings in `subjects`" in detail["message"]
    assert "by its exact spelling" in detail["message"]
    assert detail["reason"] == "too_many_spellings"
    assert detail["subjects"] == ["Lee@Acme.io", "lee@acme.io"]
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in ("Lee@Acme.io", "lee@acme.io"))
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("Lee@Acme.io", "acme", ["ns"], ["writer"]))


def test_the_route_lists_what_it_revoked_where_the_verified_pairs_pass_the_read_too(
    store: _Store,
) -> None:
    """Fails when the route's answer for a subject that more pairs with a verified email
    name than one read takes says more is revoked than `subjects` lists: the subject as
    written and its lower case hold a row, the handle of an account that verified the
    address holds none, and the message points to `subjects`."""
    from server.auth import aliases

    store.accounts += [
        {"org": "acme", "owner_email": f"u-lee-{i:04}", "contact_email": "lee@acme.io"}
        for i in range(aliases.WHOLE_TIE_ROWS + 1)
    ]
    body = {"org": "acme", "subject": "Lee@Acme.io"}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"]) == (409, "PRECONDITION_FAILED")
    assert detail["reason"] == "too_many_spellings"
    assert detail["subjects"] == ["Lee@Acme.io", "lee@acme.io"]
    assert "under the spellings in `subjects`" in detail["message"]
    assert "verified" not in detail["message"]
    assert sorted(store.revoked()) == sorted(_in_acme(s) for s in detail["subjects"])
    assert not revocation.revoked_in("u-lee-0000", "acme", issued_at=None)


def test_a_directory_that_cannot_be_read_revokes_nothing(store: _Store) -> None:
    store.directory_down = True
    with pytest.raises(ConnectionError):
        _client().post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee@acme.io"})
    assert store.revocations == [] and store.audits == []


def test_a_handle_read_that_fails_after_the_pairs_read_revokes_nothing(store: _Store) -> None:
    """Fails when a revocation records a spelling its read of the pairs answered before
    its read of the stored handles has: with that second read failing, nothing is
    recorded or audited and the route answers 503 `BACKEND_UNAVAILABLE`; sent a second
    time with both reads answering, it revokes the subject and the handle the pair ties."""
    store.accounts = [{"org": "acme", "owner_email": "u-lee", "contact_email": "lee@acme.io"}]
    store.handles_down = True
    body = {"org": "acme", "subject": "lee@acme.io"}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    assert (answer.status_code, answer.json()["detail"]["code"]) == (503, "BACKEND_UNAVAILABLE")
    assert store.revocations == [] and store.audits == []
    store.handles_down = False
    second = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    assert (second.status_code, second.json()["subjects"]) == (200, ["lee@acme.io", "u-lee"])


def test_marking_that_does_not_finish_leaves_the_revocation_and_its_audit(
    store: _Store,
) -> None:
    _lee_with_tokens_and_sessions(store)
    store.busy_names = {"child"}
    with pytest.raises(GrantBusyError):
        _client().post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee"})
    assert store.revoked()[_in_acme("lee")]["issued_before"] is None  # in force all the same
    (audit,) = store.audits
    assert audit["subject"]["token_id"] == "lee"
    store.busy_names = set()  # the retry finishes it
    out = _client().post("/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee"})
    assert out.json()["tokens"] == 2
    assert all(t["revoked_at"] is not None for n, t in store.heads().items() if n != "ci")


def test_the_list_narrows_to_one_subjects_rows(store: _Store) -> None:
    async def seed() -> None:
        await revocation.revoke("lee", reason="offboarded", revoked_by="cli:root")
        cutoff = datetime.now(UTC)
        await revocation.cut_off("lee", issued_before=cutoff, reason="bot replaced", revoked_by="x")
        await revocation.scim_revoke("lee", reason="scim: deactivated", revoked_by="scim")
        await revocation.revoke("kim", reason="left", revoked_by="cli:root")
        await revocation.revoke("lee", reason="left", revoked_by="cli:root", org="acme")
        await revocation.record_cutoff(
            "lee", org="globex", issued_before=cutoff, reason="left", revoked_by="x"
        )

    asyncio.run(seed())
    c = _client()
    mine = c.get("/v1/admin/revocations", params={"subject": "lee"}).json()["revocations"]
    assert sorted((row["jti"], row["kind"], row.get("org", "")) for row in mine) == [
        ("lee", "cutoff", ""),
        ("lee", "cutoff", "globex"),
        ("lee", "revocation", ""),
        ("lee", "revocation", "acme"),
        ("lee", "scim", ""),
    ]
    every = c.get("/v1/admin/revocations").json()["revocations"]
    assert sorted({row["jti"] for row in every}) == ["kim", "lee"] and len(every) == 6


def test_the_cli_revokes_a_subject_for_good_as_the_route_does(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    _lee_with_tokens_and_sessions(store)
    argv = ["revoke-token", "--subject", "lee", "--org", "acme", "--reason", "offboarded"]
    assert cli.main([*argv, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["matched_claim"], out["sessions"], out["tokens"]) == ("subject", 1, 2)
    assert out["org"] == "acme" and _in_acme("lee") in store.revoked()
    assert {n for n, t in store.heads().items() if t["revoked_at"] is not None} == {
        "laptop",
        "child",
    }
    (audit,) = store.audits
    assert audit["org"] == "acme" and audit["actor"].startswith("cli:")
    assert audit["subject"]["tokens"] == 2


def test_the_cli_revokes_a_subject_in_the_org_it_names(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--subject` without `--org` revokes anything, or a revocation with
    `--org` refuses the same name's tokens in another org."""
    assert cli.main(["revoke-token", "--subject", "ida"]) == 2
    assert "pass --org" in capsys.readouterr().err and store.revocations == []
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "initech"]) == 0
    assert "in org initech" in capsys.readouterr().out
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("ida", "initech", ["ns"], ["writer"]))
    assert verify_token(mint_token("ida", "acme", ["ns"], ["writer"])).org == "acme"
    for argv in (["--jti", "tok-1", "--org", "acme"], ["--list", "--org", "acme"]):
        assert cli.main(["revoke-token", *argv]) == 2
    assert cli.main(["revoke-token", "--subject", "acme/user:u-1", "--org", "globex"]) == 2
    assert cli.main(["revoke-token", "--subject", "sa:ci-0a1b2c"]) == 0  # the deployment's
    assert "sa:ci-0a1b2c" in store.revoked()


@pytest.mark.parametrize(
    ("org", "subject", "key"),
    [
        ("acme", "ida", "\x00in_org:acme/ida"),
        ("Acme Corp", "ida", "\x00in_org:Acme Corp/ida"),  # a name from before the label rule
        ("a/b%c", "ida", "\x00in_org:a%2Fb%25c/ida"),  # its first `/` still ends the org
        ("acme", "b/c", "\x00in_org:acme/b/c"),
        ("acme", "sa:ci-0a1b2c", "sa:ci-0a1b2c"),  # unique in the deployment
        ("acme", "acme/user:u-1", "acme/user:u-1"),  # names its org
        ("", "ida", "ida"),  # the cell's own, for every org
        ("*", "ida", "ida"),
    ],
)
def test_a_revocation_is_keyed_by_the_org_it_holds_in(org: str, subject: str, key: str) -> None:
    """Fails when a subject's key names another org than the one it is revoked in, when
    an `sa:` name, an end user's key or a revocation for every org is keyed by an org, or
    when the org read back from the key or its cutoff's is not the org as it is spelt."""
    assert revocation.subject_key(org, subject) == key
    held_in = org if key != subject else ""
    assert revocation.in_org_of(key) == held_in
    assert revocation.in_org_of(revocation.CUTOFF_PREFIX + key) == held_in
    if held_in:
        assert revocation._listed({"jti": key}) == {
            "jti": subject,
            "kind": "revocation",
            "org": org,
        }
        assert revocation.key_org(revocation.CUTOFF_PREFIX + key) == org


def test_an_org_this_deployment_does_not_know_revokes_nothing(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """A misspelt org would hold a revocation that refuses no token. Fails when the route
    or the CLI writes one, answers it as done, or refuses an `sa:` name or an end user's
    key, which hold whatever org is named."""
    initech = mint_token("ida", "initech", ["ns"], ["writer"])
    answer = _client().post("/v1/admin/revoke_subject", json={"org": "initec", "subject": "ida"})
    assert answer.status_code == 422 and "knows no org 'initec'" in answer.text
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "initec"]) == 2
    assert "knows no org 'initec'" in capsys.readouterr().err
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "-"]) == 2
    assert store.revocations == [] and store.audits == []
    assert verify_token(initech).subject == "ida"
    assert cli.main(["revoke-token", "--subject", "sa:ci-0a1b2c", "--org", "initec"]) == 0
    body = {"org": "initec", "subject": "initec/user:u-1"}
    assert _client().post("/v1/admin/revoke_subject", json=body).status_code == 200
    assert sorted(store.revoked()) == ["initec/user:u-1", "sa:ci-0a1b2c"]


def test_an_org_is_known_by_its_configuration_or_its_namespaces_alone(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org the configuration names but no namespace registers is refused, or
    when `-` or an org a cell holds with no namespace counts as known, on a cell too: a
    revocation in either would refuse no token."""
    from server.auth import subject_revocation, tenancy

    monkeypatch.setattr(settings, "code_org", "newco")
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "newco"]) == 0
    assert list(store.revoked()) == [revocation.in_org_key("newco", "ida")]

    async def held(org: str, **_: Any) -> bool:
        return True

    monkeypatch.setattr(settings, "cell", "cell-a")
    monkeypatch.setattr(tenancy, "is_held", held)

    def refusal(org: str, subject: str = "ida") -> str:
        return asyncio.run(subject_revocation.unknown_org_refusal(org, subject))

    assert refusal("-") == "org '-' names no one org: pass the subject's org"
    assert "knows no org 'heldco'" in refusal("heldco")
    assert refusal("newco") == refusal("-", "sa:ci-0a1b2c") == ""


def test_a_blank_or_star_org_refuses_a_subject_of_one_org(store: _Store) -> None:
    """A blank or `*` org stores a person's revocation under the key of every org
    (`revocation.subject_key`). Fails when either answers a person's subject as known, so a
    caller that skips its own name check revokes the person in every org. An `sa:` name and
    an end user's key keep their own key whatever the org, so neither is refused."""
    from server.auth import subject_revocation

    def refusal(org: str, subject: str) -> str:
        return asyncio.run(subject_revocation.unknown_org_refusal(org, subject))

    for org in ("", "*"):
        assert "names no one org" in refusal(org, "ida"), org
        assert refusal(org, "sa:ci-0a1b2c") == refusal(org, "acme/user:u-1") == "", org


def test_an_org_the_directory_holds_with_no_namespace_is_known_with_no_router(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted org's erasure took its namespaces, and its tokens serve again after a
    switch to the Postgres authority. Fails when the org directory of a deployment with no
    router holds the org and its subject's revocation is refused, or when that directory is
    asked on a cell or under the Postgres authority, which read none."""
    from server.auth import subject_revocation
    from server.core import pg, pg_registry

    store.directory_orgs.add("goneco")
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "goneco"]) == 0
    assert list(store.revoked()) == [revocation.in_org_key("goneco", "ida")]

    def refusal() -> str:
        return asyncio.run(subject_revocation.unknown_org_refusal("goneco", "ida"))

    with monkeypatch.context() as m:
        m.setattr(settings, "cell", "cell-a")
        assert "knows no org 'goneco'" in refusal()

    async def no_rows(*_: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "matches", no_rows)
    assert "knows no org 'goneco'" in refusal()


def test_an_org_that_cannot_be_looked_up_revokes_nothing(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a subject is revoked in an org whose namespaces cannot be read, when the
    route answers anything but 503 `BACKEND_UNAVAILABLE`, or when the CLI says it is done."""
    store.orgs_down = True
    body = {"org": "initech", "subject": "ida"}
    answer = _client_answering_errors().post("/v1/admin/revoke_subject", json=body)
    assert (answer.status_code, answer.json()["detail"]["code"]) == (503, "BACKEND_UNAVAILABLE")
    assert "ClickHouse is away" not in answer.text
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "initech"]) == 1
    assert "could not be looked up" in capsys.readouterr().err
    assert store.revocations == [] and store.audits == []


def test_an_org_named_before_the_label_rule_keeps_its_revocation_to_itself(
    store: _Store,
) -> None:
    """An org name that is not a DNS label, which may hold `/`, still gets a revocation of
    its own. Fails when its key holds in every org, when its org is listed under another
    spelling, or when another org's account of that name is refused."""
    legacy = "Acme Corp/eu"
    store.orgs.add(legacy)
    answer = _client().post("/v1/admin/revoke_subject", json={"org": legacy, "subject": "ida"})
    assert answer.status_code == 200, answer.text
    assert list(store.revoked()) == ["\x00in_org:Acme Corp%2Feu/ida"]
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("ida", legacy, ["ns"], ["writer"]))
    assert verify_token(mint_token("ida", "acme", ["ns"], ["writer"])).org == "acme"
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("ida", "*", ["ns"], ["writer"]))
    listed = asyncio.run(revocation.list_active(subject="ida"))
    assert [(r["kind"], r["org"], r["jti"]) for r in listed] == [("revocation", legacy, "ida")]


def test_an_org_spelt_with_other_capitals_keeps_its_revocation_to_itself(
    store: _Store,
) -> None:
    """Org names are case-sensitive: an org named with capitals before the DNS-label rule
    and a label org of the same letters are two orgs. Fails when a revocation in one refuses
    the other's account of that name, in the token check or in the case-folded check a
    trusted caller and a steward go through, or when it stops covering the subject's other
    spellings in its own org."""
    store.orgs.add("Acme")
    answer = _client().post("/v1/admin/revoke_subject", json={"org": "Acme", "subject": "Ida"})
    assert answer.status_code == 200, answer.text
    with pytest.raises(TokenError, match="revoked"):
        verify_token(mint_token("Ida", "Acme", ["ns"], ["writer"]))
    assert verify_token(mint_token("Ida", "acme", ["ns"], ["writer"])).org == "acme"
    assert revocation.revoked_outright_any_case("ida", "Acme")
    assert revocation.revoked_outright_any_case("ida", "*")
    assert not revocation.revoked_outright_any_case("ida", "acme")
    assert not revocation.revoked_outright_any_case("IDA", "ACME")


def test_a_row_from_before_the_upgrade_is_narrowed_by_its_jti(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    """A subject's row that names no org locks the name out of every org. Revoking it in
    the org meant and narrowing the old row lets another org's account of that name back
    in. Fails when the narrowing is refused, restores a token issued before it, or lets
    the revoked org's account back in."""
    from server.auth.jwt import _check_not_revoked, _check_revoked_in_org
    from server.cli.access import _revocation_floor
    from server.core.datetimes import as_aware_utc

    def refused(org: str, iat: int) -> bool:
        try:
            _check_not_revoked({"sub": "ida", "iat": iat})
            _check_revoked_in_org({"sub": "ida", "iat": iat}, org)
        except TokenError:
            return True
        return False

    asyncio.run(revocation.revoke("ida", reason="left", revoked_by="cli:root"))
    assert cli.main(["revoke-token", "--subject", "ida", "--org", "initech"]) == 0
    floor = as_aware_utc(_revocation_floor(store.revoked()["ida"]))
    narrowing = ["revoke-token", "--jti", "ida", "--issued-before", floor.isoformat()]
    assert cli.main(narrowing) == 0
    assert "for tokens issued before" in capsys.readouterr().out
    before, after = int(floor.timestamp()) - 1, int(floor.timestamp())
    assert not refused("acme", after)
    assert refused("acme", before) and refused("initech", before) and refused("initech", after)
    scim = ["revoke-token", "--jti", "ida", "--scim", "--issued-before", floor.isoformat()]
    assert cli.main(scim) == 2 and "pass --subject" in capsys.readouterr().err


def test_a_cli_revocation_that_lapses_leaves_the_token_list_alone(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    _lee_with_tokens_and_sessions(store)
    marked = len(store.tokens)
    lapses = ["--expires-at", "2099-01-01T00:00:00Z"]
    rc = cli.main(["revoke-token", "--subject", "lee", "--org", "acme", *lapses])
    assert rc == 0 and "sign-in session" not in capsys.readouterr().out
    assert len(store.tokens) == marked  # they work again once it lapses
    assert store.revoked()[_in_acme("lee")]["expires_at"] == datetime(2099, 1, 1)
    assert "tokens" not in store.audits[0]["subject"]


def test_a_cli_revocation_whose_marking_fails_says_run_it_again(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    _lee_with_tokens_and_sessions(store)
    store.busy_names = {"laptop"}
    assert cli.main(["revoke-token", "--subject", "lee", "--org", "acme"]) == 1
    err = capsys.readouterr().err
    assert "revoked 'lee', but marking the tokens it made revoked did not finish" in err
    assert "laptop" in err and "run it again" in err
    assert _in_acme("lee") in store.revoked()


def test_a_cli_revocation_the_lease_store_refuses_writes_nothing_and_says_so(
    store: _Store, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases

    async def away(name: str, **_: Any) -> None:
        raise leases.LeaseUnavailable("the lease store did not answer")

    monkeypatch.setattr(leases, "take", away)
    assert cli.main(["revoke-token", "--subject", "lee", "--org", "acme"]) == 1
    err = capsys.readouterr().err
    assert "revocation not recorded, nothing was written" in err and "did not answer" in err
    assert store.revocations == [] and store.audits == []


@pytest.mark.parametrize("target", [["--subject", "lee", "--org", "acme"], ["--jti", "tok-1"]])
def test_a_cli_revocation_whose_commit_answer_was_lost_says_it_may_be_recorded(
    store: _Store,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    target: list[str],
) -> None:
    from server.core import pg

    async def lost(*_a: Any, **_k: Any) -> None:
        raise pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)

    monkeypatch.setattr(revocation, "revoke", lost)
    assert cli.main(["revoke-token", *target]) == 1
    err = capsys.readouterr().err
    assert "revocation may be recorded, run it again" in err and "answer was lost" in err
    assert "not recorded" not in err and "nothing was written" not in err


def test_a_cli_repeat_says_already_revoked_and_keeps_the_first_reason(
    store: _Store, capsys: pytest.CaptureFixture[str]
) -> None:
    lee = ["revoke-token", "--subject", "lee", "--org", "acme"]
    assert cli.main([*lee, "--reason", "offboarded"]) == 0
    written = len(store.revocations)
    capsys.readouterr()
    assert cli.main([*lee, "--reason", "again"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("already revoked subject 'lee' for good") and ": offboarded" in out
    assert len(store.revocations) == written
    assert store.revoked()[_in_acme("lee")]["reason"] == "offboarded"
    assert cli.main([*lee, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["already_revoked"] is True


def test_the_list_is_bounded_and_narrowed_by_time(store: _Store) -> None:
    async def seed() -> None:
        for n in range(3):
            await revocation.revoke(f"sa:old-{n}", reason="r", revoked_by="x")

    asyncio.run(seed())
    c = _client()
    assert len(c.get("/v1/admin/revocations", params={"limit": 2}).json()["revocations"]) == 2
    assert c.get("/v1/admin/revocations", params={"limit": 0}).status_code == 422
    later = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    assert c.get("/v1/admin/revocations", params={"since": later}).json()["revocations"] == []
    assert (
        c.get("/v1/admin/revocations", params={"since": "2026-01-01T00:00:00"}).status_code == 422
    )
    padded = c.get("/v1/admin/revocations", params={"subject": " sa:old-1 "}).json()
    assert [row["jti"] for row in padded["revocations"]] == ["sa:old-1"]


def test_recording_a_later_alias_failure_still_audits_earlier_revocations(store, monkeypatch):
    store.accounts.append(
        {"org": "acme", "owner_email": "account-id", "contact_email": "lee@example.com"}
    )
    insert = store.insert

    async def fail_login_subject(table, rows, **kwargs):
        if table == "loom.revoked_tokens" and any(r["jti"] == _in_acme("account-id") for r in rows):
            raise ConnectionError("revocation write unavailable")
        return await insert(table, rows, **kwargs)

    monkeypatch.setattr(store, "insert", fail_login_subject)
    with pytest.raises(ConnectionError):
        _client().post(
            "/v1/admin/revoke_subject", json={"org": "acme", "subject": "lee@example.com"}
        )
    assert set(store.revoked()) == {_in_acme("lee@example.com")}
    assert [row["subject"]["token_id"] for row in store.audits] == ["lee@example.com"]


@pytest.mark.parametrize("cutoff", [False, True])
def test_a_committed_revocation_is_audited_without_waiting_for_refresh(store, monkeypatch, cutoff):
    from contextlib import asynccontextmanager

    from server.auth import subject_revocation
    from server.core import leases

    holding = leases.holding

    @asynccontextmanager
    async def brief_claim(name, **kwargs):
        async with holding(name, ttl_s=0.05, wait_s=0) as held:
            yield held

    async def blocked_refresh():
        await asyncio.Event().wait()

    monkeypatch.setattr(leases, "holding", brief_claim)
    monkeypatch.setattr(revocation, "refresh", blocked_refresh)
    at = datetime.now(UTC) - timedelta(hours=1) if cutoff else None
    asyncio.run(subject_revocation.revoke_in_org("acme", "lee", by="admin", at=at))
    assert len(store.revocations) == 1
    assert [row["subject"]["token_id"] for row in store.audits] == ["lee"]


@pytest.mark.parametrize("cutoff", [False, True])
def test_retaining_a_revocation_updates_the_local_snapshot(store, monkeypatch, cutoff):
    from server.auth import subject_revocation

    at = datetime.now(UTC) - timedelta(hours=1) if cutoff else None
    asyncio.run(subject_revocation.record("lee", org="acme", by="other-replica", at=at))
    monkeypatch.setattr(revocation, "_revoked_jtis", set())
    monkeypatch.setattr(revocation, "_revoked_before", {})
    monkeypatch.setattr(revocation, "_cut_off", {})
    monkeypatch.setattr(revocation, "_recent", [])
    done = asyncio.run(subject_revocation.revoke_in_org("acme", "lee", by="admin", at=at))
    assert done[0][1].kept
    assert revocation.is_revoked(
        "lee", issued_at=int((datetime.now(UTC) - timedelta(days=1)).timestamp()), org="acme"
    )


@pytest.mark.parametrize("held_in", ["acme", ""])  # in its org, or a row from before orgs
@pytest.mark.parametrize("narrowing", ["cutoff", "expiry"])
@pytest.mark.parametrize("subject", ["lee", " lee "])
def test_the_cli_cannot_restore_tokens_whose_names_were_freed(
    store, capsys, held_in, narrowing, subject
):
    """A revocation for good in the org, and one that names no org (written before
    revocations named their org), are not narrowed: the first by `--subject --org`, the
    second by `--jti`, the only flag that reaches its key."""
    from server.auth import subject_revocation
    from server.auth.jwt import _check_not_revoked, _check_revoked_in_org

    now = datetime.now(UTC).replace(microsecond=0)
    issued = now - timedelta(hours=1)
    store.tokens.append(_token("laptop", "lee", created_at=issued.replace(tzinfo=None)))
    asyncio.run(revocation.refresh())
    asyncio.run(subject_revocation.revoke_subject("lee", by="cli:root", org=held_in))
    key = revocation.subject_key(held_in, "lee")
    before = dict(store.revoked()[key])
    option = (
        ["--issued-before", (now - timedelta(hours=2)).isoformat()]
        if narrowing == "cutoff"
        else ["--expires-at", (now + timedelta(days=1)).isoformat()]
    )
    target = ["--subject", subject, "--org", held_in] if held_in else ["--jti", subject]
    rc = cli.main(["revoke-token", *target, *option])
    assert store.heads()["laptop"]["revoked_at"] is not None
    made = {"sub": "sa:laptop-abc123", "creator": "lee", "iat": int(issued.timestamp())}
    with pytest.raises(TokenError, match="revoked"):
        _check_not_revoked(made)
        _check_revoked_in_org(made, "acme")
    assert rc == 2
    assert store.revoked()[key] == before


def test_the_cli_allows_new_tokens_after_a_safe_cutoff(store, capsys):
    from server.cli.access import _revocation_floor
    from server.core.datetimes import as_aware_utc

    lee = ["revoke-token", "--subject", "lee", "--org", "acme"]
    assert cli.main(lee) == 0
    capsys.readouterr()
    floor = as_aware_utc(_revocation_floor(store.revoked()[_in_acme("lee")]))
    assert cli.main([*lee, "--issued-before", floor.isoformat()]) == 0
    assert revocation.is_revoked("lee", issued_at=int(floor.timestamp()) - 1, org="acme")
    assert not revocation.is_revoked("lee", issued_at=int(floor.timestamp()), org="acme")
