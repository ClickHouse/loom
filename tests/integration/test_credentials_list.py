"""`credentials.list` on the test's own ClickHouse, through the real HTTP transport in this
process on a server that requires a token: the org admin's list of the org's stored
credentials, which holds no value; each kind's row, by age or by reference; the cut each
caller gets, an org admin's without a restricted namespace hidden from it, equal to a twin
org's in which that namespace holds nothing, and a namespace admin's to the namespaces it
administers; changes outside a view that leave its answer as it was; each removal taking
its row out of every list; the refusals for another org, the deployment and a role below
admin; the deployment's values in force; a page walk; the age a value's token dates, with
`credential_max_age_days` marking it overdue; and the deployment's audit key, which only
the deployment's list holds.

The Postgres authority's rows are listed in their own suites: a sign-in connection's with
its removal (`org.sso.delete`) in test_org_oidc_connections_pg.py, and a read-service
connection's account with its removal (`knowledge.source.worker_disconnect`) in
test_worker_disconnect.py."""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from server.core import instances
from server.identity.domain.credentials import Cursor, credential_id, encode_cursor
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.unit._fleet import lowest_live

PLAIN = "plain-credential-canary"
PURPOSE = "knowledge_sources.credential"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates and handlers over HTTP, with the admin routes a platform
    admin registers and disables a bot and revokes a subject on, on a server that requires
    a token, in this process, beside this process's ClickHouse client; tracker sources
    registered here are read."""
    import os

    import httpx

    from server.auth import account_lifecycle, revocation
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import org_router
    from server.identity.app.admin_account_routes import router as admin_routes
    from server.knowledge.app.connected_accounts import stop_subjects
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)

    lowest_live(monkeypatch, instances.schema_version())  # this process sends no heartbeat

    async def stop_without_provider(subjects: list[str], **kw: Any) -> None:
        # A revocation stops its subject's accounts here; no provider is called from a test.
        await stop_subjects(subjects, **{**kw, "revoke": False})

    monkeypatch.setattr(account_lifecycle, "_stopper", stop_without_provider)
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        app.include_router(admin_routes)
        app.include_router(org_router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)
    _tracker_registry().reset_for_tests()  # the next refresh reads the table again


async def _post(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        "/v1/credentials.list",
        json=body,
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )


async def _deployment_page(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    """A page of the deployment's list, which `/v1/admin/credentials.list` alone answers."""
    return await client.post(
        "/v1/admin/credentials.list",
        json=body,
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )


async def _listed(client: Any, bearer: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    r = await _post(client, bearer, body or {})
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


def _without_time(answer: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in answer.items() if k != "as_of"}


def _org_admin(mint: Any, org: str) -> str:
    return mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=f"owner-{org}@example.com",
        is_service_account=False,
    )


def _ns_token(mint: Any, org: str, ns: str, role: str) -> str:
    return mint(org=org, namespaces=[ns], roles=[role], subject=f"{role}-{ns}@example.com")


async def _source(org: str, ns: str, name: str, *, sealed: str | None = None) -> str:
    """A shared source of `ns` holding a stored credential; the stored text."""
    from server.core import secrets_at_rest
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    enc = sealed if sealed is not None else secrets_at_rest.seal(PURPOSE, PLAIN)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name=name,
            kind="slack",
            source_id=str(uuid.uuid4()),
            items=[{"type": "channel", "id": "C1"}],
            credential_enc=enc,
            created_by="ana@example.com",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
    )
    return enc


def _sealed_days_ago(days: int) -> str:
    """A token made `days` back under a key no root opens: its head dates it all the same."""
    at = int((datetime.now(UTC) - timedelta(days=days, hours=1)).timestamp())
    return Fernet(Fernet.generate_key()).encrypt_at_time(PLAIN.encode(), at).decode()


def _restrict(ch: Any, org: str, ns: str) -> None:
    """The directory row classifying `ns` restricted, written before any request names
    the org so the first snapshot of it already holds the restriction."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch.insert(
        "loom.namespaces",
        [
            [
                org,
                ns,
                "ops@example.com",
                "restricted",
                [],
                True,
                "",
                "private",
                "restricted",
                now,
                now,
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "description",
            "tags",
            "active",
            "kind",
            "visibility",
            "classification",
            "created_at",
            "updated_at",
        ],
    )


def _sources_of(answer: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted(
        (c["namespace"], c["holder"]["name"])
        for c in answer["credentials"]
        if c["kind"] == "source" and c["holder"]
    )


async def test_an_org_admin_lists_a_stored_credential_and_never_its_value(
    served: Any, mint_test_token: Any
) -> None:
    from server.core.sealed_columns import USES_NOTE

    org, ns = unique_org("cred-list"), "support"
    enc = await _source(org, ns, "chat")

    answer = await _listed(served, _org_admin(mint_test_token, org))

    [row] = answer["credentials"]
    assert (row["kind"], row["org"], row["owner_scope"], row["namespace"]) == (
        "source",
        org,
        "namespace",
        ns,
    )
    assert row["holder"] == {"kind": "source", "namespace": ns, "name": "chat"}
    assert row["held_by"] == "loom" and row["root"] == "sealing" and row["proof"] == ""
    assert row["age_days"] == 0 and row["sealed_at"] and not row["overdue"]
    assert [(u["kind"], u["namespace"], u["name"]) for u in row["uses"]] == [("source", ns, "chat")]
    assert row["scope"] == ["slack"] and row["uses_total"] == 1
    assert answer["uses_note"] == USES_NOTE and answer["max_age_days"] == 0
    assert answer["next_cursor"] is None
    # Neither the value nor the head of its stored text.
    r = await _post(served, _org_admin(mint_test_token, org), {})
    assert PLAIN not in r.text and enc[:12] not in r.text


async def test_credentials_list_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """The admin of namespace N lists the org's credentials before and after namespace R
    stores one. Fails when the two answers differ, or name R or its source; R's admin
    lists R's alone, and a token of another org is refused."""
    org, tag = unique_org("cred-leak"), uuid.uuid4().hex[:6]
    ns_n, ns_r = f"cred-n-{tag}", f"cred-r-{tag}"
    await _source(org, ns_n, "notes")
    admin_n = _ns_token(mint_test_token, org, ns_n, "admin")
    before = await _listed(served, admin_n)

    await _source(org, ns_r, "plans")
    theirs = await _post(served, admin_n, {})

    assert theirs.status_code == 200, theirs.text[:300]
    assert _without_time(theirs.json()) == _without_time(before)
    assert ns_r not in theirs.text and "plans" not in theirs.text
    assert _sources_of(before) == [(ns_n, "notes")]
    assert _sources_of(await _listed(served, _ns_token(mint_test_token, org, ns_r, "admin"))) == [
        (ns_r, "plans")
    ]
    foreign = _org_admin(mint_test_token, unique_org("cred-foreign"))
    refused = await _post(served, foreign, {"org": org})
    assert refused.status_code == 403, refused.text[:300]
    assert ns_r not in refused.text and ns_n not in refused.text


async def test_an_org_admin_gets_no_row_of_a_restricted_namespace_hidden_from_it(
    served: Any, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("cred-restricted"), uuid.uuid4().hex[:6]
    ns_n, ns_r = f"cred-n-{tag}", f"cred-r-{tag}"
    _restrict(ch_client, org, ns_r)
    await _source(org, ns_n, "notes")
    await _source(org, ns_r, "plans")

    r = await _post(served, _org_admin(mint_test_token, org), {})

    assert r.status_code == 200, r.text[:300]
    assert _sources_of(r.json()) == [(ns_n, "notes")]
    assert ns_r not in r.text and "plans" not in r.text


async def test_another_org_the_deployment_and_a_role_below_admin_are_refused(
    served: Any, mint_test_token: Any
) -> None:
    org, other, ns = unique_org("cred-a"), unique_org("cred-b"), "support"
    await _source(org, ns, "chat")
    admin_b = _org_admin(mint_test_token, other)

    assert (await _listed(served, admin_b))["credentials"] == []
    for bearer, body in (
        (admin_b, {"org": org}),
        (_org_admin(mint_test_token, org), {"scope": "deployment"}),
        (_ns_token(mint_test_token, org, ns, "writer"), {}),
        (_ns_token(mint_test_token, org, ns, "viewer"), {}),
    ):
        r = await _post(served, bearer, body)
        assert r.status_code == 403, (body, r.text[:300])
        assert "chat" not in r.text
    # A cursor names the list it pages, and pages no other.
    stray = encode_cursor(Cursor("loom.knowledge_sources.credential_enc", ("x",), "org", other))
    r = await _post(served, _org_admin(mint_test_token, org), {"cursor": stray})
    assert r.status_code == 422, r.text[:300]


async def test_a_platform_admin_lists_the_deployment_on_the_admin_route(
    served: Any, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the deployment list misses the signing key in force or the analysis
    service's secret, lists a retired key, which no rotation would take off, or lists any
    org's row; or when the op answers a platform admin's call."""
    org, ns, tag = unique_org("cred-platform"), "support", uuid.uuid4().hex[:8]
    await _source(org, ns, "chat")
    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])
    # Sealed under a key no root opens, so no process of the suite signs with either key or
    # opens the secret; each is deleted at the end.
    sealed, now = _sealed_days_ago(3), datetime.now(UTC)
    live, retired, analysis = f"cred-live-{tag}", f"cred-retired-{tag}", 1 + secrets.randbelow(255)
    seeded = (
        ("loom.signing_keys", "kid", live),
        ("loom.signing_keys", "kid", retired),
        ("loom.analysis_secrets", "id", str(analysis)),
    )
    ids = {
        value: credential_id(f"{table}.{'sealed' if key == 'id' else 'sealed_key'}", (value,))
        for table, key, value in seeded
    }
    ch_client.insert(
        "loom.signing_keys",
        [
            [live, "RS256", sealed, now, now + timedelta(days=3650), None],
            [retired, "RS256", sealed, now, now - timedelta(days=1), now],
        ],
        column_names=["kid", "algorithm", "sealed_key", "created_at", "activate_at", "retired_at"],
    )
    ch_client.insert(
        "loom.analysis_secrets",
        [[analysis, sealed, 2**62]],
        column_names=["id", "sealed", "version"],
    )
    try:
        # platform_admin reaches no tenant: the op refuses the call in either scope.
        for body in ({"org": org}, {"scope": "deployment"}):
            r = await _post(served, platform, body)
            assert r.status_code == 403, (body, r.text[:300])

        # The deployment list walks the deployment's own values alone: the signing keys
        # first, the analysis secret after them.
        seen: list[dict[str, Any]] = []
        cursor = None
        while True:
            r = await _deployment_page(served, platform, {"limit": 500, "cursor": cursor})
            assert r.status_code == 200, r.text[:500]
            page = r.json()
            seen += page["credentials"]
            cursor = page["next_cursor"]
            if cursor is None or any(c["credential_id"] == ids[str(analysis)] for c in seen):
                break
    finally:
        for table, key, value in seeded:
            ch_client.command(
                f"DELETE FROM {table} WHERE toString({key}) = {{v:String}}",
                parameters={"v": value},
            )
    assert {c["owner_scope"] for c in seen} == {"deployment"}
    by_id = {c["credential_id"]: c for c in seen}
    key, secret = by_id[ids[live]], by_id[ids[str(analysis)]]
    assert (key["kind"], key["owner_scope"], key["org"]) == ("signing_key", "deployment", "")
    assert _uses(key) == [("", "token_signing", "")]
    assert key["age_days"] == 3 and key["root"] == "none" and key["held_by"] == "loom"
    assert (secret["kind"], _uses(secret)) == ("service_secret", [("", "analysis", "")])
    assert ids[retired] not in by_id
    assert sealed[:12] not in json.dumps(seen)


async def test_a_platform_admin_lists_the_audit_key_by_age_and_never_its_private_part(
    served: Any, mint_test_token: Any
) -> None:
    from server.core import audit_keys
    from server.core.ch import get_client

    # `keep=None` blanks no retired key's private part: this process cannot tell which key
    # the server under test, on this ClickHouse, still signs its governance journal with.
    await audit_keys.ensure(keep=None)
    sealed = await get_client().query_all(
        "SELECT sealed_private FROM loom.audit_keys FINAL WHERE sealed_private != ''"
    )
    assert sealed, "no audit key was made"
    org = unique_org("cred-audit")
    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])

    seen: list[dict[str, Any]] = []
    cursor = None
    while True:
        r = await _deployment_page(served, platform, {"limit": 500, "cursor": cursor})
        assert r.status_code == 200, r.text[:500]
        assert "PRIVATE KEY" not in r.text
        assert not [s for s in sealed if str(s["sealed_private"])[:12] in r.text]
        page = r.json()
        seen += [c for c in page["credentials"] if c["kind"] == "audit_key"]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen, "the audit key is not listed"
    for row in seen:
        assert (row["org"], row["owner_scope"], row["held_by"]) == ("", "deployment", "loom")
        assert row["age_days"] is not None and row["age_days"] >= 0 and row["sealed_at"]
    # Only the deployment's list holds it, never an org's.
    org_list = await _listed(served, _org_admin(mint_test_token, org), {"org": org})
    assert not [c for c in org_list["credentials"] if c["kind"] == "audit_key"]


async def test_a_page_walk_visits_the_rows_one_listing_returns(
    served: Any, mint_test_token: Any
) -> None:
    org = unique_org("cred-pages")
    for ns, name in (("a", "one"), ("a", "two"), ("b", "three")):
        await _source(org, ns, name)
    admin = _org_admin(mint_test_token, org)
    whole = [c["credential_id"] for c in (await _listed(served, admin))["credentials"]]

    walked: list[str] = []
    cursor = None
    while True:
        page = await _listed(served, admin, {"limit": 1, "cursor": cursor})
        assert len(page["credentials"]) <= 1
        walked += [c["credential_id"] for c in page["credentials"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert walked == whole and len(whole) == 3


async def test_a_value_past_the_age_limit_is_overdue_by_its_tokens_time(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    org, ns = unique_org("cred-age"), "support"
    await _source(org, ns, "old", sealed=_sealed_days_ago(40))
    await _source(org, ns, "new")
    admin = _org_admin(mint_test_token, org)
    monkeypatch.setattr(settings, "credential_max_age_days", 30)

    answer = await _listed(served, admin)
    by_name = {c["holder"]["name"]: c for c in answer["credentials"]}
    assert answer["max_age_days"] == 30
    assert (by_name["old"]["age_days"], by_name["old"]["overdue"]) == (40, True)
    assert by_name["old"]["root"] == "none"  # its key is no root's
    assert (by_name["new"]["age_days"], by_name["new"]["overdue"]) == (0, False)
    overdue = await _listed(served, admin, {"overdue_only": True})
    assert [c["holder"]["name"] for c in overdue["credentials"]] == ["old"]

    monkeypatch.setattr(settings, "credential_max_age_days", 0)
    answer = await _listed(served, admin)
    assert answer["max_age_days"] == 0 and not any(c["overdue"] for c in answer["credentials"])


# --- each kind's row, the restricted cut and each removal -----------------------------

HOURS_AGO = 1  # a connection made this long back, which a provider refresh does not move
WORKER = "sync-worker@example.com"
DIGEST = "ab" * 32


def _tracker_registry() -> Any:
    from server.tracker.app import registry_sources

    return registry_sources


def _connection_id() -> str:
    """A live connection's id: its key, then its generation, which a stop changes."""
    return f"{uuid.uuid4().hex}/1{uuid.uuid4().hex[1:]}"


def _sealed_back(purpose: str, plain: str, *, days: int) -> str:
    """`plain` sealed under the token signing secret, which no root opens, its token dated
    `days` back: its head dates it all the same."""
    from server.core import secrets_at_rest
    from server.settings import settings

    at = int((datetime.now(UTC) - timedelta(days=days)).timestamp())
    key = secrets_at_rest._fernet(purpose, str(settings.jwt_secret))
    return str(key.encrypt_at_time(plain.encode(), at).decode())


def _namespace(ch: Any, org: str, ns: str, *, restricted: bool = False) -> None:
    """The directory row of `ns`, restricted or not, written before any request names the
    org so the first snapshot of it already holds it."""
    if restricted:
        _restrict(ch, org, ns)
        return
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch.insert(
        "loom.namespaces",
        [[org, ns, "ops@example.com", "", True, now, now]],
        column_names=["org", "namespace", "owner_email", "description", "active"]
        + ["created_at", "updated_at"],
    )


async def _account(
    org: str, subject: str, connection_id: str, *, enc: str, email: str = ""
) -> None:
    """`subject`'s connected account, holding `enc`, connected `HOURS_AGO` back."""
    from server.core import secrets_at_rest
    from server.knowledge.domain.connected_accounts import ConnectedAccount
    from server.knowledge.store import connected_accounts

    await connected_accounts.put(
        ConnectedAccount(
            org=org,
            subject=subject,
            kind="notion",
            connection_id=connection_id,
            account_email_enc=secrets_at_rest.seal("connected_accounts.email", email),
            credential_enc=enc,
            scopes=("read_content",),
            active=True,
            connected_at=(datetime.now(UTC) - timedelta(hours=HOURS_AGO)).replace(
                minute=0, second=0, microsecond=0
            ),
        )
    )


async def _connected_source(org: str, ns: str, name: str, owner: str, connection_id: str) -> str:
    """A source of `ns` reading through `owner`'s connected account; its id."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    source_id = str(uuid.uuid4())
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name=name,
            kind="notion",
            source_id=source_id,
            items=[{"type": "page", "id": f"page-{name}"}],
            credential_mode="connected",
            owner_subject=owner,
            connection_id=connection_id,
            created_by=owner,
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
    )
    return source_id


async def _assigned(org: str, ns: str, name: str, *, digest: str, source_id: str) -> None:
    """A source of `ns` assigned to the sync worker's profile pinned by `digest`."""
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.store import sources

    config = AssignedSourceConfig(
        version=1,
        reader="docs",
        ref=f"ref-{name}",
        generation=1,
        profile_digest=digest,
        selection="listed",
        changed_since=True,
        max_documents=100,
        paused=False,
    )
    await sources.insert_assigned_source(
        encode_assigned_source(
            org=org,
            namespace=ns,
            name=name,
            source_id=source_id,
            worker_subject=WORKER,
            registrant="ops@example.com",
            access="namespace",
            config=config,
            items=(AssignedItem(id="scope-0001"),),
        )
    )


async def _worker_source(org: str, ns: str, name: str, *, connection: uuid.UUID) -> uuid.UUID:
    """A source of `ns` its owner reads through a read-service connection; the worker id."""
    from server.knowledge.domain.mcp_worker_source import (
        WORKER_SOURCE_VERSION,
        WorkerSourceConfig,
        encode_worker_source,
    )
    from server.knowledge.store import sources

    worker_id = uuid.uuid4()
    config = WorkerSourceConfig(
        version=WORKER_SOURCE_VERSION,
        worker_id=worker_id,
        profile_digest=DIGEST,
        approval_generation=1,
        owner_connection_id=connection,
        owner_connection_generation=3,
        selection_generation=1,
        mode="snapshot",
        reader_policy="owner_only",
    )
    await sources.insert_worker_registration(
        encode_worker_source(
            org=org,
            namespace=ns,
            name=name,
            source_id=uuid.uuid4(),
            owner="ana@example.com",
            config=config,
            selection=({"type": "resource", "id": "doc:one"},),  # type: ignore[arg-type]
        )
    )
    return worker_id


async def _tracker(org: str, name: str, namespaces: dict[str, bool], *, mapping: str = "") -> None:
    """A tracker source registered in `org`, feeding `namespaces` (each restricted or not)."""
    from server.tracker.domain.sources import DbSource

    registry = _tracker_registry()
    await registry.insert_source(
        DbSource(
            org=org,
            name=name,
            host="tracker.example.com",
            port=8443,
            secure=True,
            database="records",
            user="loom_ro",
            password=f"tracker-{PLAIN}",
            namespaces={
                ns: {"repos": [f"acme/{ns}"], "restricted": hidden, "join_policy": ""}
                for ns, hidden in namespaces.items()
            },
            created_by="ana@example.com",
            mapping_json=mapping,
        ),
        password=f"tracker-{PLAIN}",
    )
    await registry.refresh_db_sources(force=True)


async def _history(org: str, ns: str, name: str) -> str:
    """A query-history registration of `ns`; its stored password."""
    from server.core import secrets_at_rest
    from server.knowledge.store import query_history

    enc = secrets_at_rest.seal("query_history_sources.password", f"history-{PLAIN}")
    await query_history.insert(
        {
            "org": org,
            "namespace": ns,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "name": name,
            "source_id": str(uuid.uuid4()),
            "host": "db.example.com",
            "port": 9440,
            "secure": True,
            "user": "loom_history",
            "password_enc": enc,
            "cluster": "",
            "databases": ["analytics"],
            "actor": "ana@example.com",
            "source_class": "asserted",
            "created_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
            "tombstoned_at": None,
            "version": 1,
            "query_log": 1,
        }
    )
    return enc


async def _bot(client: Any, mint: Any, org: str, name: str, roles: list[str]) -> None:
    """A bot of `org` holding `roles` (`<namespace>=<role>`), registered by a platform admin."""
    r = await client.post(
        "/v1/admin/bots.create",
        json={"name": name, "org": org, "namespace_roles": roles, "generate_key": True},
        headers={"Authorization": f"Bearer {_platform(mint, org)}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]


def _platform(mint: Any, org: str) -> str:
    return mint(
        org=org,
        namespaces=["*"],
        roles=["platform_admin"],
        subject=f"ops-{org}@example.com",
        is_service_account=False,
    )


async def _admin_call(client: Any, mint: Any, org: str, route: str, body: dict[str, Any]) -> Any:
    r = await client.post(
        f"/v1/admin/{route}",
        json=body,
        headers={"Authorization": f"Bearer {_platform(mint, org)}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    return r.json()


async def _op(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


def _uses(row: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(u["namespace"], u["name"], u["role"]) for u in row["uses"]]


def _never_empty_holders(answer: dict[str, Any]) -> None:
    """A source's, a repository's or a registration's row always names a use."""
    for row in answer["credentials"]:
        if row["holder"] is not None and row["kind"] != "tracker_source":
            assert row["uses"], row


async def test_each_kind_is_listed_by_age_or_by_reference_and_never_by_value(
    served: Any, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a kind's row is missing or wrong, when a sync-worker profile has a row of
    its own instead of naming itself on each source it serves, when a reference row has an
    age, when a tracker source's row misreads its feed, or when the body holds a value, a
    stored head or an account's address."""
    from server.core.sealed_columns import FEED_REFERENCE, NO_FEED_RUN, USES_NOTE

    org = unique_org("cred-kinds")
    ns, ops = "support", "ops"
    shared = await _source(org, ns, "chat")
    push = _sealed_back("knowledge_source_push.secret", f"push-{PLAIN}", days=3)
    ch_client.insert(
        "loom.knowledge_source_push",
        [[org, ns, "hints", str(uuid.uuid4()), "notion", "1", "f", push, "ana@example.com"]],
        column_names=["org", "namespace", "name", "source_id", "provider", "generation"]
        + ["fingerprint", "secret_enc", "actor"],
    )
    account = _sealed_back("connected_accounts.credential", f"account-{PLAIN}", days=0)
    conn = _connection_id()
    await _account(org, "quinn", conn, enc=account, email="quinn@example.com")
    await _connected_source(org, ns, "pages", "quinn", conn)
    history = await _history(org, ops, "warehouse")
    for name in ("wiki", "handbook"):
        await _assigned(org, ops, name, digest=DIGEST, source_id=str(uuid.uuid4()))
    connection = uuid.uuid4()
    worker_id = await _worker_source(org, ops, "drive-mirror", connection=connection)
    await _tracker(org, "fed", {"tracker-fed": False})
    await _tracker(org, "quiet", {"tracker-quiet": False})
    await _tracker(org, "refused", {"tracker-refused": False})
    await _tracker(org, "mapped", {"tracker-mapped": False}, mapping='{"tables": {}}')
    from server.tracker.app import sources as tracker_sources

    await tracker_sources.record_feed_run(org, "fed", provider="github", ok=True)
    await tracker_sources.record_feed_run(
        org, "refused", provider="github", ok=False, error="refused"
    )

    r = await _post(served, _org_admin(mint_test_token, org), {"limit": 500})
    assert r.status_code == 200, r.text[:500]
    answer = r.json()
    rows = answer["credentials"]
    by = {(c["kind"], c["holder"]["name"] if c["holder"] else c["owner"]): c for c in rows}

    assert by[("source", "chat")]["held_by"] == "loom"
    assert by[("push_source", "hints")]["age_days"] == 3
    quinn = by[("connected_account", "quinn")]
    assert _uses(quinn) == [(ns, "pages", "")] and quinn["scope"] == ["read_content"]
    assert by[("query_history_registration", "warehouse")]["scope"] == ["analytics"]
    # The profile names itself on each source it serves, by subject and digest, and has no
    # row of its own; the operator's secret store keeps it, so it has no age.
    for name in ("wiki", "handbook"):
        served_row = by[("source", name)]
        assert served_row["held_by"] == "operator_secret_store"
        assert served_row["reference"]["worker_subject"] == WORKER
        assert served_row["reference"]["profile_digest"] == DIGEST
        assert served_row["age_days"] is None and served_row["root"] is None
    assert not any(c["owner"] == WORKER for c in rows)
    [link] = [c for c in rows if c["kind"] == "read_service_connection"]
    # An operator's record, owned by the collection of the source that names it.
    assert (link["owner_scope"], link["namespace"], link["owner"]) == ("namespace", ops, "")
    assert link["reference"]["worker_id"] == str(worker_id)
    assert link["reference"]["connection_id"] == str(connection)
    assert link["reference"]["generation"] == 3
    assert _uses(link) == [(ops, "drive-mirror", "")]
    assert link["held_by"] == "operator_secret_store" and link["age_days"] is None
    # Each contract-mode tracker names its feed's keeper, with its last run or none.
    fed = by[("tracker_source", "fed")]["feed"]
    assert fed["reference"] == FEED_REFERENCE and (fed["provider"], fed["ok"]) == ("github", True)
    quiet = by[("tracker_source", "quiet")]["feed"]
    assert quiet["last_run"] == NO_FEED_RUN and quiet["last_run_at"] is None
    refused = by[("tracker_source", "refused")]["feed"]
    assert (refused["ok"], refused["error"]) == (False, "refused")
    assert by[("tracker_source", "mapped")]["feed"] is None
    assert _uses(by[("tracker_source", "fed")]) == [("tracker-fed", "fed", "")]
    _never_empty_holders(answer)
    assert answer["uses_note"] == USES_NOTE
    # No value, no head of a stored value, and no account's address.
    for stored in (shared, push, account, history):
        assert stored[:12] not in r.text
    assert PLAIN not in r.text and "quinn@example.com" not in r.text


@dataclass(frozen=True)
class _Restricted:
    """One org's restricted fixture: restricted namespace R (with its tracker namespace TR)
    and ordinary N (with TN). S, R's source, alone uses K1; bot B (key K2) holds a role on
    R and N; Q's connected account K3 feeds a source in each of R and N; K4, Una's
    connected account, feeds none; the sync-worker profile P1 serves only R's source W;
    R's source M reads through a read-service connection with no account row; the tracker
    source Tq feeds TR and TN. Pat consented to B on R and N, and Ray on R alone. A twin
    holds nothing in R, and Pat's consent there names N alone."""

    org: str
    bot: str
    q_r: str  # the source id of Q's source in R

    R = "cred-r"
    N = "cred-n"
    TR = "tracker-r"
    TN = "tracker-n"
    Q = "quinn@example.com"
    UNA = "una@example.com"
    PAT = "pat@example.com"
    RAY = "ray@example.com"
    R_ADMIN = "ro@example.com"  # an admin of R and TR by a direct grant, and of nothing else
    GRANTED = "granted@example.com"  # an org admin with a direct admin grant on R and TR


async def _restricted(
    client: Any, mint: Any, ch: Any, label: str, *, twin: bool = False, stored: dict[str, str]
) -> _Restricted:
    """The restricted fixture in a new org; with `twin`, R holds nothing and B no role on
    R. `stored` holds the accounts' sealed values, shared by both orgs."""
    w = _Restricted
    org = unique_org(label)
    for ns, hidden in ((w.R, True), (w.TR, True), (w.N, False), (w.TN, False)):
        _namespace(ch, org, ns, restricted=hidden)
    ch.insert(
        "loom.namespace_grants",
        [
            [org, ns, who, "admin", "ops@example.com", 1]
            for ns in (w.R, w.TR)
            for who in (w.R_ADMIN, w.GRANTED)
        ],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    await _account(org, w.Q, stored["k3_id"], enc=stored["k3"])
    await _account(org, w.UNA, stored["k4_id"], enc=stored["k4"])
    await _connected_source(org, w.N, "q-notes", w.Q, stored["k3_id"])
    q_r = ""
    if not twin:
        await _source(org, w.R, "plans")
        q_r = await _connected_source(org, w.R, "q-plans", w.Q, stored["k3_id"])
        await _assigned(org, w.R, "wiki", digest=DIGEST, source_id=stored["p1"])
        await _worker_source(org, w.R, "mirror", connection=uuid.UUID(stored["m"]))
    await _tracker(org, "tq", {w.TN: False} if twin else {w.TR: True, w.TN: False})
    bot = f"b{uuid.uuid4().hex[:8]}"
    await _bot(
        client, mint, org, bot, [f"{w.N}=viewer"] if twin else [f"{w.R}=writer", f"{w.N}=viewer"]
    )
    await _consent(org, bot, w.PAT, [w.N] if twin else [w.R, w.N])
    if not twin:
        await _consent(org, bot, w.RAY, [w.R])
    return _Restricted(org, bot, q_r)


async def _consent(org: str, bot: str, person: str, namespaces: list[str]) -> None:
    """`person`'s live consent to `bot` on `namespaces`, as an approval records it."""
    from server.auth import consent

    seen = consent.Seen()
    await consent.record(
        org, bot, person, roles=[(ns, "viewer") for ns in namespaces], days=30, seen=seen
    )
    assert seen.landed


@pytest_asyncio.fixture
async def stored() -> dict[str, str]:
    return {
        "k3": _sealed_back("connected_accounts.credential", f"k3-{PLAIN}", days=10),
        "k4": _sealed_back("connected_accounts.credential", f"k4-{PLAIN}", days=10),
        "k3_id": _connection_id(),
        "k4_id": _connection_id(),
        "p1": str(uuid.uuid4()),
        "m": str(uuid.uuid4()),
    }


def _shape(answer: dict[str, Any], bot: str) -> list[dict[str, Any]]:
    """Each row as two orgs compare: without its id, org and seal time, the bot named B."""
    out = []
    for row in answer["credentials"]:
        kept = {k: v for k, v in row.items() if k not in ("credential_id", "org", "sealed_at")}
        text = json.dumps(kept, sort_keys=True).replace(bot, "B")
        out.append(json.loads(text))
    return out


def _cut(answer: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (c["kind"], c["holder"]["name"] if c["holder"] else c["owner"]): c
        for c in answer["credentials"]
    }


async def test_an_org_admin_sees_what_a_twin_org_without_the_restricted_namespace_shows(
    served: Any, mint_test_token: Any, ch_client: Any, stored: dict[str, str]
) -> None:
    """Fails when an org admin without R's grant is listed K1, a use in R or TR, a bot's role
    on R, the profile serving R, R's read-service connection or Ray's consent on R, or when
    its answer differs from a twin org's in which R holds nothing, or when a page walk
    visits other rows."""
    w = await _restricted(served, mint_test_token, ch_client, "cred-cut", stored=stored)
    twin = await _restricted(
        served, mint_test_token, ch_client, "cred-twin", twin=True, stored=stored
    )

    mine = await _listed(served, _org_admin(mint_test_token, w.org))
    theirs = await _listed(served, _org_admin(mint_test_token, twin.org))

    cut = _cut(mine)
    assert _uses(cut[("connected_account", w.Q)]) == [(w.N, "q-notes", "")]
    assert _uses(cut[("connected_account", w.UNA)]) == []
    assert _uses(cut[("tracker_source", "tq")]) == [(w.TN, "tq", "")]
    assert _uses(cut[("bot_key", w.bot)]) == [(w.N, w.bot, "viewer")]
    assert _uses(cut[("delegation", w.PAT)]) == [(w.N, w.bot, "")]
    assert ("source", "plans") not in cut and ("delegation", w.RAY) not in cut
    assert not any(c["reference"] and c["reference"]["worker_subject"] for c in mine["credentials"])
    assert not any(c["kind"] == "read_service_connection" for c in mine["credentials"])
    body = json.dumps(mine)
    for hidden in (w.R, w.TR, "plans", "q-plans", "wiki", WORKER, w.RAY, stored["m"]):
        assert hidden not in body
    assert _shape(mine, w.bot) == _shape(theirs, twin.bot)
    _never_empty_holders(mine)

    admin = _org_admin(mint_test_token, w.org)
    walked: list[str] = []
    cursor = None
    while True:
        page = await _listed(served, admin, {"limit": 1, "cursor": cursor})
        walked += [c["credential_id"] for c in page["credentials"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert walked == [c["credential_id"] for c in mine["credentials"]]


async def test_changes_outside_the_view_leave_its_answer_as_it_was(
    served: Any, mint_test_token: Any, ch_client: Any, stored: dict[str, str]
) -> None:
    """Fails when a source Una adds in R, a sync of R's source through K3, a provider
    refresh of K3, a swap of P1 or the retirement of S changes the org admin's answer, ages
    and verifications included; or when S's removal leaves K1 in R's admin's list."""
    from server.knowledge.store import sources

    w = await _restricted(served, mint_test_token, ch_client, "cred-still", stored=stored)
    admin = _org_admin(mint_test_token, w.org)
    r_admin = mint_test_token(org=w.org, namespaces=[w.R, w.TR], roles=["admin"], subject=w.R_ADMIN)
    before = await _listed(served, admin)
    assert ("source", "plans") in _cut(await _listed(served, r_admin))

    await _connected_source(w.org, w.R, "u-plans", w.UNA, stored["k4_id"])
    synced = datetime.now(UTC).replace(microsecond=0).isoformat()
    await sources.write_state(
        w.org,
        w.R,
        "q-plans",
        source_id=w.q_r,
        state_value="ok",
        detail={"status": "ok", "last_synced_at": synced},
    )
    await _account(
        w.org, w.Q, stored["k3_id"], enc=_sealed_back("connected_accounts.credential", "k3", days=0)
    )
    await _assigned(w.org, w.R, "wiki", digest="cd" * 32, source_id=stored["p1"])
    removed = await _op(
        served,
        r_admin,
        "knowledge.source.remove",
        {"org": w.org, "namespace": w.R, "name": "plans", "confirm": "plans"},
    )
    assert removed.status_code == 200, removed.text[:500]

    after = await _listed(served, admin)
    assert _without_time(after) == _without_time(before)
    mine = _cut(await _listed(served, r_admin))
    assert ("source", "plans") not in mine
    # R's admin sees the sync it may see: K3's verification through R's source.
    assert mine[("connected_account", w.Q)]["verified_at"] is not None

    # Q's source in N goes: K3 stays, with no use the org admin sees; once Q is revoked,
    # it leaves every list.
    n_admin = mint_test_token(
        org=w.org, namespaces=[w.N], roles=["admin"], subject="na@example.com"
    )
    gone = await _op(
        served,
        n_admin,
        "knowledge.source.remove",
        {"org": w.org, "namespace": w.N, "name": "q-notes", "confirm": "q-notes"},
    )
    assert gone.status_code == 200, gone.text[:500]
    assert _uses(_cut(await _listed(served, admin))[("connected_account", w.Q)]) == []
    await _admin_call(
        served, mint_test_token, w.org, "revoke_subject", {"org": w.org, "subject": w.Q}
    )
    for bearer, body in ((admin, {}), (r_admin, {})):
        assert ("connected_account", w.Q) not in _cut(await _listed(served, bearer, body))


async def test_each_reader_gets_its_own_cut_of_the_restricted_fixture(
    served: Any,
    mint_test_token: Any,
    ch_client: Any,
    stored: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when R's admin is listed a use in N, a bot key or an unused account; when its
    holder call answers another row; when a platform admin's op call is answered; when a
    grant on R does not admit R's rows; or when an untold view lists a use or a scope."""
    from server.auth import org_view

    w = await _restricted(served, mint_test_token, ch_client, "cred-readers", stored=stored)

    # R's admin: R's rows and uses alone, never N's, a bot key or an unused account.
    r_admin = mint_test_token(org=w.org, namespaces=[w.R, w.TR], roles=["admin"], subject=w.R_ADMIN)
    theirs = await _listed(served, r_admin)
    cut = _cut(theirs)
    assert _uses(cut[("source", "plans")]) == [(w.R, "plans", "")]
    assert _uses(cut[("connected_account", w.Q)]) == [(w.R, "q-plans", "")]
    assert _uses(cut[("tracker_source", "tq")]) == [(w.TR, "tq", "")]
    assert cut[("source", "wiki")]["reference"]["worker_subject"] == WORKER
    link = cut[("read_service_connection", "")]
    assert (link["namespace"], link["reference"]["connection_id"]) == (w.R, stored["m"])
    assert _uses(cut[("delegation", w.PAT)]) == [(w.R, w.bot, "")]
    assert _uses(cut[("delegation", w.RAY)]) == [(w.R, w.bot, "")]
    assert not any(c["kind"] == "bot_key" for c in theirs["credentials"])
    assert ("connected_account", w.UNA) not in cut
    assert w.N not in json.dumps(theirs) and w.TN not in json.dumps(theirs)
    for holder, key in (
        ({"kind": "source", "namespace": w.R, "name": "plans"}, ("source", "plans")),
        ({"kind": "tracker_source", "namespace": "", "name": "tq"}, ("tracker_source", "tq")),
    ):
        [one] = (await _listed(served, r_admin, {"holders": [holder]}))["credentials"]
        assert one == cut[key]

    # A platform admin lists no org's credentials: the op refuses it.
    r = await _post(served, _platform(mint_test_token, w.org), {"org": w.org})
    assert r.status_code == 403, r.text[:300]

    # An org admin with a direct grant on R reaches R's rows.
    reach = mint_test_token(
        org=w.org,
        namespaces=["*", w.R, w.TR],
        roles=["org_admin"],
        subject=w.GRANTED,
        is_service_account=False,
    )
    reached = _cut(await _listed(served, reach))
    assert ("source", "plans") in reached and ("delegation", w.RAY) in reached
    assert (w.R, "q-plans", "") in _uses(reached[("connected_account", w.Q)])
    assert (w.TR, "tq", "") in _uses(reached[("tracker_source", "tq")])

    # The org admin may not retire a tracker source feeding a namespace hidden from it,
    # and the refusal names no namespace.
    refused = await _op(
        served,
        _org_admin(mint_test_token, w.org),
        "tracker.source.remove",
        {"org": w.org, "name": "tq", "confirm": "tq"},
    )
    assert refused.status_code == 403, refused.text[:500]
    assert w.TR not in refused.text and w.TN not in refused.text

    # A view that cannot be told admits no namespace row and no use.
    async def untold(auth: Any, org: str, **_: Any) -> None:
        return None

    monkeypatch.setattr(org_view, "org_wide_view", untold)
    blind = await _listed(served, _org_admin(mint_test_token, w.org))
    assert all(c["owner_scope"] != "namespace" for c in blind["credentials"])
    assert all(c["uses"] == [] and c["scope"] == [] for c in blind["credentials"])
    assert all(c["kind"] != "delegation" for c in blind["credentials"])


async def test_each_removal_takes_its_row_out_of_every_list(
    served: Any, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removed source, repository, tracker source, query-history registration,
    disabled bot, disconnected account or revoked owner's account stays in any caller's
    list, or when the removed registry row still holds its sealed value."""
    from server.code.app.index import repo_registry
    from server.knowledge.app import connected_accounts
    from server.knowledge.store import query_history

    org, tag = unique_org("cred-gone"), uuid.uuid4().hex[:6]
    ns, tn, code = "cred-n", "tracker-n", f"code-cred-{tag}-main"
    for name in (ns, tn):
        _namespace(ch_client, org, name)
    await _source(org, ns, "chat")
    await _history(org, ns, "warehouse")
    await _tracker(org, "tq", {tn: False})
    await repo_registry.insert_entry(
        org=org,
        namespace=code,
        repo=f"acme/cred-{tag}",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token=f"repo-{PLAIN}",
        path_prefixes=[],
        exclude=[],
        created_by="ana@example.com",
    )
    bot = f"b{uuid.uuid4().hex[:8]}"
    await _bot(served, mint_test_token, org, bot, [f"{ns}=viewer"])
    departed, leaving = f"una-{tag}@example.com", f"lee-{tag}@example.com"
    for owner in (departed, leaving):
        await _account(
            org,
            owner,
            _connection_id(),
            enc=_sealed_back("connected_accounts.credential", "k4", days=0),
        )

    ns_admin = mint_test_token(
        org=org, namespaces=[ns, tn], roles=["admin"], subject="na@example.com"
    )
    repo_admin = mint_test_token(
        org=org, namespaces=[code], roles=["admin"], subject="ra@example.com"
    )
    callers = {
        "org admin": (_org_admin(mint_test_token, org), {}),
        "namespace admin": (ns_admin, {}),
        "repository admin": (repo_admin, {}),
    }
    gone = {
        ("source", "chat"),
        ("query_history_registration", "warehouse"),
        ("tracker_source", "tq"),
        ("repository", f"acme/cred-{tag}"),
        ("bot_key", bot),
        ("connected_account", departed),
        ("connected_account", leaving),
    }
    seen: set[tuple[str, str]] = set()
    for bearer, body in callers.values():
        answer = await _listed(served, bearer, body)
        _never_empty_holders(answer)
        seen |= set(_cut(answer))
    assert gone <= seen

    for bearer, op, body in (
        (ns_admin, "knowledge.source.remove", {"namespace": ns, "name": "chat", "confirm": "chat"}),
        (ns_admin, "knowledge.query_history.remove", {"namespace": ns, "name": "warehouse"}),
        (ns_admin, "tracker.source.remove", {"name": "tq", "confirm": "tq"}),
        (repo_admin, "code.repo.remove", {"namespace": code, "confirm": code}),
    ):
        done = await _op(served, bearer, op, {"org": org, **body})
        assert done.status_code == 200, (op, done.text[:500])
    await _admin_call(served, mint_test_token, org, "bots.disable", {"name": bot})
    await _admin_call(
        served, mint_test_token, org, "revoke_subject", {"org": org, "subject": departed}
    )

    # `connection.disconnect`'s removal, for its owner; no provider is called from a test.
    async def no_provider(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(connected_accounts, "_revoke", no_provider)
    await connected_accounts.disconnect(org, leaving, "notion")

    for who, (bearer, body) in callers.items():
        answer = await _listed(served, bearer, body)
        assert not gone & set(_cut(answer)), who
        _never_empty_holders(answer)
    # A removed row an older build left holding its password is no credential.
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch_client.insert(
        "loom.qa_sources",
        [
            [
                org,
                "tq",
                "tracker.example.com",
                "records",
                "loom_ro",
                "stale",
                "ana",
                False,
                now,
                2**62,
            ]
        ],
        column_names=["org", "name", "host", "database", "user", "password_enc", "created_by"]
        + ["active", "updated_at", "version"],
    )
    for who, (bearer, body) in callers.items():
        assert ("tracker_source", "tq") not in _cut(await _listed(served, bearer, body)), who
    ch_client.command(
        "DELETE FROM loom.qa_sources WHERE org = {org:String} AND password_enc = 'stale'",
        parameters={"org": org},
    )

    # The removed registry rows hold no sealed value. A removal's detached namespace
    # erasure may already have deleted the row, which leaves no value either.
    found = await query_history.find(org, ns, "warehouse")
    assert found is not None and found["password_enc"] == ""
    for table, column, key, name in (
        ("loom.knowledge_sources", "credential_enc", "name", "chat"),
        ("loom.qa_sources", "password_enc", "name", "tq"),
        ("loom.code_repos", "github_token_enc", "namespace", code),
    ):
        rows = ch_client.query(
            f"SELECT {column} FROM {table} FINAL WHERE org = {{org:String}} "
            f"AND {key} = {{name:String}}",
            parameters={"org": org, "name": name},
        ).result_rows
        assert rows in ([], [("",)]), table
