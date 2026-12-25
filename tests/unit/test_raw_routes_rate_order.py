"""The routes outside the op registry draw their rate limits in the op order: the
org's and the credential's buckets once the token is verified and before any
authorization read, then the namespace's bucket before the audit row and the
first-write registration. knowledge.download and task.watch drew no rate limit
before; each now draws its op's (knowledge.get, task.updates) once per stream."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from server.auth.jwt import AuthInfo
from server.core import ratelimit
from server.core.errors import register_exception_handler
from server.core.ratelimit import Limit, Limiter, op_class_for
from server.operations.base import Role

ORG, NS = "acme", "vault"
BEARER = {"Authorization": "Bearer alice"}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> Iterator[dict[str, Any]]:
    """alice's bearer verifies; a limiter of this test's own; every audit row, first-write
    registration and authorization read lands in `seen`."""
    settings_override(ratelimit_shared="off", replica_count=1, web_workers=1)
    limiter = Limiter()
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    seen: dict[str, list[Any]] = {"audit": [], "registered": [], "authorized": []}
    alice = AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(side_effect=lambda token: alice)
    )

    async def _audit(auth: Any, **kw: Any) -> bool:
        seen["audit"].append(kw["op"])
        return True

    async def _register(*_a: Any, **kw: Any) -> None:
        seen["registered"].append(kw["namespace"])

    async def _authorized(*_a: Any, **_k: Any) -> None:
        seen["authorized"].append(True)

    yield {"seen": seen, "limiter": limiter, "fakes": (_audit, _register, _authorized)}


def _client(module: Any) -> AsyncClient:
    app = FastAPI()
    register_exception_handler(app)
    module.attach(app)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _org_spent(limiter: Limiter, op_name: str) -> None:
    """The org's bucket for `op_name` holds no token."""
    limiter.set_org_limit(ORG, op_class_for(op_name), Limit(capacity=1, rate=1e-9))
    assert limiter.check_caller(ORG, None, op_name).allowed


def _namespace_spent(limiter: Limiter, op_name: str, namespace: str = NS) -> None:
    """The namespace's bucket for `op_name` holds no token."""
    limiter.set_namespace_limit(namespace, op_class_for(op_name), Limit(capacity=1, rate=1e-9))
    assert limiter.check(namespace, op_name, org=ORG, org_tier=False).allowed


def _wire(monkeypatch: pytest.MonkeyPatch, module: Any, world: dict[str, Any]) -> None:
    audit, register, authorized = world["fakes"]
    monkeypatch.setattr(module, "note_restricted_access", audit, raising=False)
    monkeypatch.setattr(module, "maybe_autoregister", register, raising=False)
    monkeypatch.setattr(module, "check_authorized", authorized, raising=False)


async def _download(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, headers: dict[str, str] = BEARER
) -> Any:
    from server.knowledge.app import download_routes
    from server.knowledge.store import documents as documents_repo

    async def _no_doc(*_a: Any, **_k: Any) -> None:
        return None

    _wire(monkeypatch, download_routes, world)
    monkeypatch.setattr(documents_repo, "get_one", _no_doc)
    async with _client(download_routes) as c:
        return await c.get(
            "/v1/knowledge.download",
            params={"org": ORG, "namespace": NS, "source_uri": "a.md"},
            headers=headers,
        )


@pytest.mark.asyncio
async def test_a_download_over_its_orgs_rate_is_refused_before_authorization(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_spent(world["limiter"], "knowledge.get")
    r = await _download(world, monkeypatch)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "RATE_LIMITED"
    assert world["seen"]["authorized"] == [] and world["seen"]["audit"] == []


@pytest.mark.asyncio
async def test_a_download_over_its_namespaces_rate_leaves_no_audit_row(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespace_spent(world["limiter"], "knowledge.get")
    r = await _download(world, monkeypatch)
    assert r.status_code == 429
    assert world["seen"]["authorized"] == [True] and world["seen"]["audit"] == []
    # Refused before its handler: the org token came back.
    org = world["limiter"]._org_buckets[(ORG, "knowledge.read")]
    assert org.tokens == pytest.approx(org.capacity, abs=0.01)


@pytest.mark.asyncio
async def test_an_admitted_download_draws_its_buckets_once(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    r = await _download(world, monkeypatch)
    assert r.status_code == 404  # admitted: the miss is the document's
    assert world["seen"]["audit"] == ["knowledge.download"]
    org = world["limiter"]._org_buckets[(ORG, "knowledge.read")]
    assert org.tokens == pytest.approx(org.capacity - 1, abs=0.01)


@pytest.mark.asyncio
async def test_a_failed_limiter_judges_a_download_by_the_identity_it_runs_as(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """Under `admit_interactive` the namespace tier asks whether the download is a person's
    own read of the identity it runs as, as the op gate does: a trusted caller's own read is
    one, its read acting for another subject is not, and a failed limiter refuses it."""
    from server.core import limiter_errors
    from server.knowledge.app import download_routes

    settings_override(ratelimit_on_error="admit_interactive", trusted_callers="gateway")
    gateway = AuthInfo(
        subject="gateway", org=ORG, namespaces=(NS,), roles=(Role.WRITER,), is_service_account=False
    )
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(side_effect=lambda token: gateway)
    )

    async def _may_act(*_a: Any, **_k: Any) -> None:
        return None

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("bucket table unreadable")

    monkeypatch.setattr(download_routes, "check_acted_for", _may_act)
    monkeypatch.setattr(world["limiter"], "check", _boom)
    monkeypatch.setattr(limiter_errors, "_gates", {})
    monkeypatch.setattr(limiter_errors, "_totals", {})
    assert (await _download(world, monkeypatch)).status_code == 404  # admitted: no document
    r = await _download(world, monkeypatch, {**BEARER, "X-Loom-On-Behalf-Of": "u1@example.com"})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["reason"] == "rate_limiter_unavailable"
    assert world["seen"]["audit"] == ["knowledge.download"]
    # Counted under the op whose buckets the route draws.
    assert limiter_errors.totals() == {
        ("knowledge.get", "admitted"): 1,
        ("knowledge.get", "refused"): 1,
    }


async def _watch(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, params: dict[str, Any] | None = None
) -> Any:
    from server.tasks.app import common as task_common
    from server.tasks.app import watch_routes
    from server.tasks.store import repo

    reads: list[str] = []

    async def _inbox(org: str, inbox: str) -> dict[str, Any]:
        reads.append(inbox)
        return {"org": org, "inbox": inbox, "owner_namespace": NS}

    async def _in_scope(org: str, namespace: str, *, write: bool, **_k: Any) -> bool:
        return True

    async def _one_frame(**_k: Any) -> Any:
        yield "retry: 1000\n\n"

    audit = world["fakes"][0]
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", audit)
    monkeypatch.setattr(repo, "fetch_inbox_row", _inbox)
    monkeypatch.setattr(watch_routes, "event_stream", _one_frame)
    monkeypatch.setattr(task_common, "_in_scope", _in_scope)
    world["seen"]["inbox_reads"] = reads
    async with _client(watch_routes) as c:
        return await c.get(
            "/v1/task/watch",
            params=params or {"org": ORG, "inbox": "bot", "max_seconds": 1},
            headers=BEARER,
        )


@pytest.mark.asyncio
async def test_a_watch_over_its_orgs_rate_is_refused_before_the_inbox_is_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_spent(world["limiter"], "task.updates")
    r = await _watch(world, monkeypatch)
    assert r.status_code == 429
    assert world["seen"]["inbox_reads"] == [] and world["seen"]["audit"] == []


@pytest.mark.asyncio
async def test_a_watch_over_its_namespaces_rate_leaves_no_audit_row(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespace_spent(world["limiter"], "task.updates")
    r = await _watch(world, monkeypatch)
    assert r.status_code == 429
    assert world["seen"]["inbox_reads"] == ["bot"] and world["seen"]["audit"] == []


@pytest.mark.asyncio
async def test_a_wildcard_tokens_poster_watch_draws_the_orgs_bucket(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poster watch names no namespace, and a wildcard-org token's early charge draws no
    org bucket: the route draws the watched org's once the token may act in it."""
    wild = AuthInfo(
        subject="sa:ops", org="*", namespaces=(NS,), roles=(Role.WRITER,), is_service_account=True
    )
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(side_effect=lambda token: wild)
    )

    async def _may_act(*_a: Any) -> None:
        return None

    monkeypatch.setattr("server.auth.tenancy.acted_for_and_held", _may_act)
    world["limiter"].set_org_limit(ORG, op_class_for("task.updates"), Limit(capacity=1, rate=1e-9))
    poster = {"org": ORG, "posted_by_me": 1, "max_seconds": 1}
    assert (await _watch(world, monkeypatch, poster)).status_code == 200
    r = await _watch(world, monkeypatch, poster)
    assert r.status_code == 429


async def _upload(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.knowledge.app import upload_routes

    _wire(monkeypatch, upload_routes, world)

    async def _store(*_a: Any) -> JSONResponse:
        return JSONResponse({"upload_id": "u"}, status_code=201)

    monkeypatch.setattr(upload_routes, "_store", _store)
    async with _client(upload_routes) as c:
        return await c.post(
            "/v1/knowledge.upload",
            params={"org": ORG, "namespace": NS, "filename": "a.md"},
            content=b"# a\n",
            headers=BEARER,
        )


@pytest.mark.asyncio
async def test_an_upload_over_its_orgs_rate_is_refused_before_authorization(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_spent(world["limiter"], "knowledge.add")
    r = await _upload(world, monkeypatch)
    assert r.status_code == 429
    assert world["seen"]["authorized"] == []
    assert world["seen"]["audit"] == [] and world["seen"]["registered"] == []


@pytest.mark.asyncio
async def test_an_upload_over_its_namespaces_rate_leaves_no_audit_row_or_registration(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _namespace_spent(world["limiter"], "knowledge.add")
    r = await _upload(world, monkeypatch)
    assert r.status_code == 429
    assert world["seen"]["authorized"] == [True]
    assert world["seen"]["audit"] == [] and world["seen"]["registered"] == []
    # Refused before its handler: the org token came back.
    org = world["limiter"]._org_buckets[(ORG, "knowledge.add")]
    assert org.tokens == pytest.approx(org.capacity, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [_download, _watch, _upload])
async def test_a_bot_past_its_daily_cost_is_refused_as_its_ops_are(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, route: Any
) -> None:
    """Each route serves an op outside the dispatcher, so it checks the daily cost of the
    bot behind the call once the namespace's bucket admitted it, before the audit row."""
    from server.core.bot_quota import BotQuota
    from server.observability import budget

    bot = AuthInfo(
        subject="sa:b1", org=ORG, namespaces=(NS,), roles=(Role.WRITER,), is_service_account=True
    )
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(side_effect=lambda token: bot)
    )

    async def spent(org: str, name: str) -> float:
        assert (org, name) == (ORG, "b1")
        return 20.0

    monkeypatch.setattr(budget, "bot_spend", spent)
    world["limiter"].set_bot_quota(ORG, "b1", BotQuota(daily_cost_usd=20.0))
    r = await route(world, monkeypatch)
    assert r.status_code == 429, r.text
    detail = r.json()["detail"]
    assert (detail["reason"], detail["bot"]) == ("bot_daily_cost", "b1")
    assert world["seen"]["audit"] == [] and world["seen"]["registered"] == []
