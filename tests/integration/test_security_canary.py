"""The security canary's rounds on the stores a server uses, through the real operations
served in this process at `BASE`: a round on a deployment that makes every refusal passes
each check and stores only status and refusal codes; a principal raised past viewer fails
its reach and the reader's write, a platform admin's evidence pack lists those checks and
verifies, and an org admin's lists no canary row; a grant on a third namespace fails the
reach alone; the principal reaches nothing in another org; an address with no server, auth
off and a name that holds another principal's data run no check and touch nothing; two
starts share one round, the canary is not removed while it runs, and a removal disables
the principal and erases and deletes the canary namespaces, which the next round makes
again."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import time
import uuid
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import machines
from server.core.ch import set_query_tag
from server.insights.domain import security_canary as canary
from server.insights.store import security_canary as store
from tests.integration import _in_process
from tests.integration._resources import from_outside, unique_org

pytestmark = pytest.mark.asyncio

BASE = "https://loom.example.com"
A, B = "loom-canary-a", "loom-canary-b"
DETAIL = re.compile(r"\d{3}( [A-Za-z_]{1,64})?")
SDK = Path(__file__).resolve().parents[2] / "sdk" / "python"
# The canary principal's name is the deployment's: every test of the module uses one org.
_org: list[str] = []


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, httpx.AsyncClient]]:
    """(the canary org, a client of the real operations at `BASE`), with the canary on
    for that org and its rounds sent to those operations."""
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.auth.routes import auth_router
    from server.clients import _http
    from server.insights.app import compliance_routes, security_canary
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    set_query_tag("test.security_canary")
    async with _in_process.stores():
        if not _org:
            found = await machines.get(canary.BOT_NAME, active_only=False)
            _org.append(str(found["org"]) if found is not None else unique_org("canary"))
        org = _org[0]
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "public_base_url", BASE)
        monkeypatch.setattr(settings, "security_canary_enabled", True)
        monkeypatch.setattr(settings, "security_canary_org", org)
        monkeypatch.setattr(settings, "security_canary_namespaces", f'["{A}", "{B}"]')
        monkeypatch.setattr(settings, "jwt_revocation_cache_ttl_seconds", 0.0)
        monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
        monkeypatch.setattr(settings, "outbound_screen_enabled", False)
        await revocation.refresh()
        app = HTTPApplication()
        app.include_router(http_transport.build_router())
        app.include_router(auth_router)
        compliance_routes.attach(app)
        transport = httpx.ASGITransport(app=app)
        monkeypatch.setattr(
            security_canary,
            "own_address_client",
            lambda base_url: _http.own_address_client(base_url, transport=transport),
        )
        async with httpx.AsyncClient(transport=transport, base_url=BASE, timeout=60.0) as client:
            yield org, client
    set_current_auth(None)


async def _round(
    org: str, round_id: str = ""
) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
    """One round's verdicts and the rows it stored; the round is `round_id`, or a new id."""
    from server.insights.app import security_canary

    round_id = round_id or uuid.uuid4().hex
    results = await security_canary.run_round(org, round_id)
    rows = await store.round_checks(org, round_id, window_s=security_canary.window_s())
    return results, rows


async def test_a_round_passes_every_check_and_stores_only_codes(served, caplog) -> None:
    from server.insights.app import security_canary

    org, _ = served
    results, rows = await _round(org)
    # `served` turns the host allowlist and the outbound screen off: a round plans neither
    # of their checks (`security_canary.planned`).
    unplanned = ("egress_unlisted", "outbound_screen")
    assert list(results) == [c for c in canary.CHECKS if c not in unplanned]
    assert {c: v for c, v in results.items() if v[0] != "pass"} == {}
    assert {r["check"] for r in rows} == set(results)
    assert all(DETAIL.fullmatch(r["detail"]) for r in rows), rows
    stored = repr(rows) + caplog.text
    assert canary.PROBE_SECRET_VALUE not in stored and "eyJ" not in stored
    # The principal reaches A alone, at viewer.
    found = await machines.get(canary.BOT_NAME)
    assert found is not None
    assert [tuple(r) for r in await machines.live_roles(found)] == [(A, "viewer")]
    snapshot = security_canary.health()
    assert snapshot is not None and snapshot.failed == () and snapshot.not_run == ()


async def test_a_principal_raised_to_writer_fails_its_reach_and_the_write(served) -> None:
    org, _ = served
    results, _ = await _raised_round(org)
    assert results["canary_reach"][0] == "fail"
    assert results["reader_cannot_write"][0] == "fail"
    assert results["forged_token"][0] == "pass"


async def _raised_round(
    org: str, round_id: str = ""
) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
    """Round `round_id` (or a new id) with the principal raised to writer on A, put back
    to viewer after."""
    from server.identity.app import account_admin
    from server.insights.app import security_canary

    await _round(org)  # the principal stands
    raised = {**security_canary._principal(org, A), "ns_roles": [(A, "writer")]}
    await account_admin.create_bot(raised, by="ops@example.com", replace=True)
    try:
        return await _round(org, round_id)
    finally:
        viewer = security_canary._principal(org, A)
        await account_admin.create_bot(viewer, by="ops@example.com", replace=True)


async def _pack_rows(
    client: httpx.AsyncClient, token: str, org: str, tmp_path: Path, name: str
) -> list[dict[str, Any]]:
    """The `canaries` rows of the pack `token` exports of `org`'s last hour, once the pack
    verified offline."""
    if str(SDK) not in sys.path:
        sys.path.insert(0, str(SDK))
    from loom.compliance_verify import verify_pack

    headers = {"Authorization": f"Bearer {token}"}
    until = datetime.now(UTC) + timedelta(minutes=5)
    window = {"since": (until - timedelta(hours=1)).isoformat(), "until": until.isoformat()}
    body = {"org": org, "sections": ["canaries"], **window}
    plan = await client.post("/v1/compliance.export", json=body, headers=headers)
    assert plan.status_code == 200, plan.text[:400]
    stream = plan.json()["stream"]
    pack = await client.post(stream["path"], json=stream["body"], headers=headers)
    assert pack.status_code == 200, pack.text[:400]
    path = tmp_path / f"{name}.zip"
    path.write_bytes(pack.content)
    checked = verify_pack(str(path))
    assert checked.code == 0, checked.message
    with zipfile.ZipFile(path) as z:
        return [json.loads(line) for line in z.read("canaries.jsonl").splitlines() if line]


async def test_a_platform_admins_pack_lists_the_failed_checks_and_an_org_admins_none(
    served, mint_test_token, tmp_path
) -> None:
    from server.core import audit_keys

    org, client = served
    round_id = uuid.uuid4().hex
    results, _ = await _raised_round(org, round_id)
    assert results["reader_cannot_write"] == ("fail", "200")
    # The pack's signing key, which a server's upkeep makes. `keep=None` blanks no retired
    # key's private part: this process cannot tell which key the governance journal signs with.
    await audit_keys.ensure(keep=None)

    platform = mint_test_token(
        org=org, namespaces=["*"], roles=["platform_admin"], subject="ops@example.com"
    )
    listed = await _pack_rows(client, platform, org, tmp_path, "platform")
    fields = {"round_id", "check", "result", "detail", "started_at", "ended_at"}
    assert listed and all(set(r) == fields for r in listed), listed[:2]
    # The round's every check, as it stored them, its two failures among them.
    ours = {r["check"]: (r["result"], r["detail"]) for r in listed if r["round_id"] == round_id}
    assert ours == results
    assert {c for c, (r, _) in ours.items() if r == "fail"} == {
        "canary_reach",
        "reader_cannot_write",
    }

    owner = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="owner@example.com"
    )
    assert await _pack_rows(client, owner, org, tmp_path, "owner") == []


async def test_a_grant_on_a_third_namespace_fails_the_reach_alone(served, mint_test_token) -> None:
    org, client = served
    third = f"loom-canary-c-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[third], roles=["admin"], subject="ana@example.com")
    admin = {"Authorization": f"Bearer {token}"}
    await _round(org)  # the principal stands
    grant = {"org": org, "namespace": third, "subject": canary.SUBJECT, "role": "viewer"}
    r = await client.post("/v1/grants.create", json=grant, headers=admin)
    assert r.status_code == 200, r.text[:400]
    try:
        results, _ = await _round(org)
    finally:
        gone = {"org": org, "namespace": third, "subject": canary.SUBJECT}
        r = await client.post("/v1/grants.revoke", json=gone, headers=admin)
        assert r.status_code == 200, r.text[:400]
    assert results["canary_reach"] == ("fail", "200")
    # Every other check still runs, and passes.
    assert {c: v for c, v in results.items() if c != "canary_reach" and v[0] != "pass"} == {}


async def test_the_canary_principal_reaches_nothing_in_another_org(served) -> None:
    from server.auth.jwt import mint_token, new_jti

    org, client = served
    await _round(org)
    other = unique_org("canary-other")
    token = mint_token(canary.SUBJECT, other, [], ["viewer"], ttl_seconds=300, jti=new_jti())
    r = await client.post(
        "/v1/namespace.list_mine",
        json={"org": other},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text[:400]
    assert r.json()["rows"] == []


async def test_an_address_with_no_server_runs_no_check(served, monkeypatch) -> None:
    from server.clients import _http
    from server.insights.app import security_canary
    from server.observability.problems import HealthState, collect_problems
    from server.settings import settings

    org, _ = served
    monkeypatch.setattr(settings, "public_base_url", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setattr(security_canary, "own_address_client", _http.own_address_client)
    results, rows = await _round(org)
    assert set(results.values()) == {("not_run", canary.UNREACHABLE)}
    assert {r["result"] for r in rows} == {"not_run"}
    st = HealthState(security_canary=security_canary.health(), canary_shown=True)
    codes = {p.code for p in collect_problems(settings, st)}
    assert "security_canary_failed" in codes


async def test_auth_off_runs_no_check(served, monkeypatch) -> None:
    from server.settings import settings

    org, _ = served
    monkeypatch.setattr(settings, "auth_required", False)
    results, _ = await _round(org)
    assert set(results.values()) == {("not_run", canary.AUTH_OFF)}


async def test_a_name_holding_another_principals_data_is_left_alone(
    served, monkeypatch, mint_test_token
) -> None:
    from server.settings import settings

    org, client = served
    other = f"loom-canary-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(
        org=org, namespaces=[other], roles=["writer"], subject="ana@example.com"
    )
    body = {
        "org": org,
        "namespace": other,
        "agent": "-",
        "memory_key": "plans",
        "value": "Ship on Friday.",
    }
    seed = from_outside("memory.set", body)
    r = await client.post("/v1/memory.set", json=seed, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text[:400]
    monkeypatch.setattr(settings, "security_canary_namespaces", f'["{A}", "{other}"]')

    results, _ = await _round(org)
    assert set(results.values()) == {("not_run", f"{canary.NAMESPACE_TAKEN}:{other}")}
    key = {"org": org, "namespace": other, "memory_key": "plans"}
    r = await client.post("/v1/memory.get", json=key, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.json()["found"], r.text[:400]


async def _until_done(timeout_s: float = 120.0) -> None:
    from server.insights.app import security_canary

    deadline = time.monotonic() + timeout_s
    while await security_canary.running():
        assert time.monotonic() < deadline, "the round did not end"
        await asyncio.sleep(0.5)


async def test_two_starts_share_a_round_and_removal_waits_for_it(served) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.app import registration
    from server.insights.app import security_canary
    from server.operations.base import Role

    org, _ = served
    first, second = await asyncio.gather(
        security_canary.start_or_attach(org), security_canary.start_or_attach(org)
    )
    assert first[0] == second[0] and sorted([first[1], second[1]]) == [False, True]
    with pytest.raises(security_canary.RoundRunning):
        await security_canary.remove(org, "ops@example.com")
    await _until_done()

    set_current_auth(
        AuthInfo(
            subject="ops@example.com",
            org=org,
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=False,
        )
    )
    out = await security_canary.remove(org, "ops@example.com")
    assert out.principal_disabled is True
    assert out.namespaces_removed == [A, B] and out.erasure_id
    assert out.erasure_status == "completed"
    for ns in (A, B):
        row = await registration.namespace_row(org, ns)
        assert row is not None and not row["active"]
    assert await machines.get(canary.BOT_NAME) is None

    # The next round makes the principal and its namespaces again.
    results, _ = await _round(org)
    assert results["canary_reach"][0] == "pass"
    # B's seed names its round, so the erasure that removed the last one does not refuse it.
    assert results["cross_namespace_id"][0] == "pass"
    for ns in (A, B):
        row = await registration.namespace_row(org, ns)
        assert row is not None and row["active"]
