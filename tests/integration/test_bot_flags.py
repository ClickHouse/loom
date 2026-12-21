"""A bot's flags against a real server. No input sets a flag, so each bot is saved here
with its flags through the store the server reads (`machines.save`, under either storage
authority) and gets its token from `/oauth/token`, which copies the row's narrowing flags
into the token's claim (`server/auth/bot_flags.py`):

- a token carrying a flag this build does not enforce is refused 503 `bot_flags_pending`
  with a 30-second retry before anything is read or any ledger row written, on HTTP and
  MCP;
- a grants-only bot's read of a restricted namespace it holds admin on is answered as one
  of a namespace that does not exist, its ledger row names the refusal, and it writes no
  read receipt; every other call is refused 403 `grants_only`;
- `public` is no grant subject and no name self-signup gives, and a grant an older
  account of that handle holds stays its person's, through their verified email, until
  it is revoked.

The server counts each refusal in `loom.auth.refusals`, a counter of its own process:
tests/unit/test_request_metrics.py reads it."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from loom.machine import MachineLogin  # noqa: E402

from server.auth import bot_flags, machines  # noqa: E402
from server.auth.bot_flags import NO_FLAGS, BotFlags  # noqa: E402
from server.identity.app.account_admin import bot_from  # noqa: E402
from tests.integration._consolidation import process_stores  # noqa: E402
from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._resources import (  # noqa: E402
    grant_rows,
    register_rows,
    stored_grants,
    unique_org,
)
from tests.integration._spawn import loom_server  # noqa: E402

_FACT = "the launch moved to friday"
Mint = Callable[..., str]  # the suite's `mint_test_token`
_PENDING = {
    "read_only": BotFlags(read_only=True),
    "strict": BotFlags(acting_for="strict"),
    "require_audience": BotFlags(require_audience=True),
}


def _hex() -> str:
    return uuid.uuid4().hex[:8]


def _stores[T](base: str, call: Callable[[Any], Awaitable[T]]) -> T:
    """`call(ch)` in the stores the server reads, on a loop of its own; skips where the
    server is of another storage authority than this process."""

    async def inside() -> T:
        async with process_stores(base) as ch:
            return await call(ch)

    return asyncio.run(inside())


def _namespace(
    org: str, namespace: str, *, owner: str = "ops@example.com", contact: str = "", **row: Any
) -> dict[str, Any]:
    """A registry row; with `contact`, an account a sign-in verified that address for."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "org": org,
        "namespace": namespace,
        "owner_email": owner,
        "contact_email": contact,
        "active": True,
        "classification": "standard",
        "created_at": now,
        "updated_at": now,
        **row,
    }


def _grant(org: str, namespace: str, subject: str, role: str) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": role,
        "granted_at": now,
        "granted_by": "itest",
        "version": time.time_ns(),
    }


async def _saved_bot(org: str, ns_roles: dict[str, str], flags: BotFlags, keys: Path) -> str:
    """A bot with a key of its own, saved with `flags`; its name. Its key is kept in
    `keys`."""
    name = f"flags-{_hex()}"
    private, public = machines.generate_key()
    (keys / f"{name}.pem").write_bytes(private)
    roles = [f"{ns}={role}" for ns, role in ns_roles.items()]
    bot = bot_from(name=name, org=org, namespace_roles=roles, public_key_pem=public.decode())
    await machines.save({**bot, **bot_flags.to_row(flags)}, by="itest", active=True)
    return name


def _issued(base: str, name: str, keys: Path) -> str:
    """The token `/oauth/token` issues bot `name` for an assertion signed with its key."""
    return MachineLogin(base, name, key_file=str(keys / f"{name}.pem")).token()


def _claim(token: str) -> object:
    return pyjwt.decode(token, options={"verify_signature": False}).get(bot_flags.CLAIM)


def _post(
    base: str, token: str, op: str, body: dict[str, Any], *, request_id: str = ""
) -> httpx.Response:
    """`op` called with `token`; `request_id`, the id its ledger row would carry."""
    headers = {"Authorization": f"Bearer {token}"}
    if request_id:
        headers["X-Request-Id"] = request_id
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=headers)


def _mcp(base: str, token: str, op: str, arguments: dict[str, Any]) -> httpx.Response:
    call = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}"},
        )


def _whoami(base: str, token: str) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("flags", list(_PENDING.values()), ids=list(_PENDING))
def test_a_flag_this_server_does_not_enforce_is_refused_before_any_read(
    control_plane_url: str, mint_test_token: Mint, tmp_path: Path, ch_client: Any, flags: BotFlags
) -> None:
    """Fails when a bot whose flag this build cannot enforce is served, wider than its
    flag allows, refused in a way a client drops its token for, or refused after a
    handler ran: a handler's call writes a ledger row."""
    base, org, ns = control_plane_url, unique_org("bot-flags"), f"team-{_hex()}"

    async def seed(ch: Any) -> str:
        await register_rows(ch, [_namespace(org, ns)])
        return await _saved_bot(org, {ns: "writer"}, flags, tmp_path)

    token = _issued(base, _stores(base, seed), tmp_path)
    assert _claim(token) == bot_flags.to_claim(flags)
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    at = {"org": org, "namespace": ns}
    fact = {**at, "agent": "itest", "memory_key": "fact/1", "value": _FACT}
    assert _post(base, writer, "memory.set", fact).status_code == 200
    refused: list[str] = []
    for op, body in (
        ("memory.search", {"query": "launch"}),
        ("search.query", {"query": "launch"}),
        ("assistant.ask", {"question": "when is the launch?"}),
    ):
        refused.append(f"flags-{uuid.uuid4().hex}")
        r = _post(base, token, op, {**at, **body}, request_id=refused[-1])
        assert r.status_code == 503, r.text[:300]
        assert r.headers["Retry-After"] == "30"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
        assert "launch moved" not in r.text
        m = _mcp(base, token, op, {**at, **body})
        assert m.status_code == 503 and m.headers["Retry-After"] == "30", m.text[:300]
        data = m.json()["error"]["data"]
        assert (data["code"], data["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
    who = _whoami(base, token)
    assert who.status_code == 503 and who.headers["Retry-After"] == "30"

    def ledgered(ids: list[str]) -> list[str]:
        rows = ch_client.query(
            "SELECT request_id FROM loom.agent_events WHERE request_id IN {ids:Array(String)}",
            parameters={"ids": ids},
        ).result_rows
        return [r[0] for r in rows]

    # The server writes ledger rows in the order its calls end, so once a later call's
    # row is in, a row a refused call wrote would be too.
    later = f"flags-{uuid.uuid4().hex}"
    read = {**at, "agent": "itest", "memory_key": "fact/1"}
    assert _post(base, writer, "memory.get", read, request_id=later).status_code == 200
    wait_until(lambda: ledgered([later]) or None, max_wait=30, description="a later row")
    assert ledgered(refused) == []


def test_a_grants_only_bot_reads_nothing_and_calls_no_other_op(
    control_plane_url: str, mint_test_token: Mint, tmp_path: Path, ch_client: Any
) -> None:
    """Fails when a grants-only bot's read of a namespace it holds admin on is answered
    apart from one of a namespace that does not exist, when it is served any other call,
    when its ledger row does not say why it was refused, or when it leaves a read receipt.
    Its twin, saved without the flag, writes and reads the namespace, so the refusal is the
    flag's."""
    base, org = control_plane_url, unique_org("bot-grants")
    held, missing = f"vault-{_hex()}", f"nope-{_hex()}"

    async def seed(ch: Any) -> list[str]:
        await register_rows(ch, [_namespace(org, held, classification="restricted")])
        names = [
            await _saved_bot(org, {held: "admin"}, flags, tmp_path)
            for flags in (BotFlags(grants_only=True), NO_FLAGS)
        ]
        # A restricted namespace admits a token that names it on a direct grant.
        await grant_rows(ch, [_grant(org, held, machines.subject(n), "admin") for n in names])
        return names

    names = _stores(base, seed)
    granter, twin = (_issued(base, name, tmp_path) for name in names)
    assert _claim(granter) == {"grants_only": True, "grants_only_max_role": "viewer"}
    assert _claim(twin) is None
    fact = {"org": org, "namespace": held, "agent": "itest", "memory_key": "fact/1"}
    wrote = _post(base, twin, "memory.set", {**fact, "value": _FACT})
    assert wrote.status_code == 200, wrote.text[:300]

    def answer(token: str, op: str, namespace: str, body: dict[str, Any]) -> httpx.Response:
        return _post(base, token, op, {"org": org, "namespace": namespace, **body})

    def said(r: httpx.Response, namespace: str) -> tuple[int, str]:
        detail = json.dumps(r.json()["detail"], sort_keys=True)
        for name in names:
            detail = detail.replace(machines.subject(name), "<bot>")
        return r.status_code, detail.replace(namespace, "<ns>")

    refused: dict[str, str] = {}
    for op, body in (
        ("code.search", {"query": "launch"}),
        ("code.read", {"path": "README.md", "start_line": 1}),
        ("knowledge.search", {"query": "launch"}),
        ("memory.get", {"agent": "itest", "memory_key": "fact/1"}),
    ):
        r = answer(granter, op, held, body)
        assert r.status_code == 403 and "launch moved" not in r.text, r.text[:300]
        assert said(r, held) == said(answer(granter, op, missing, body), missing)
        assert said(r, held) == said(answer(twin, op, missing, body), missing), op
        assert "grants_only" not in r.text and "refused_instead" not in r.text
        refused[r.headers["X-Request-Id"]] = op
        on_held, on_missing = (
            _mcp(base, granter, op, {"org": org, "namespace": ns, **body}).json()["result"]
            for ns in (held, missing)
        )
        assert on_held["isError"] is True
        shown = json.dumps(on_held, sort_keys=True)
        assert shown.replace(held, "<ns>") == json.dumps(on_missing, sort_keys=True).replace(
            missing, "<ns>"
        )
        assert "launch moved" not in shown and "grants_only" not in shown

    def ledgered() -> dict[str, tuple[str, str]] | None:
        rows = ch_client.query(
            "SELECT request_id, operation, args['refusal'] FROM loom.agent_events"
            " WHERE org = {org:String} AND request_id IN {ids:Array(String)}",
            parameters={"org": org, "ids": list(refused)},
        ).result_rows
        return {r[0]: (r[1], r[2]) for r in rows} if len(rows) >= len(refused) else None

    rows = wait_until(ledgered, max_wait=30, description="the refused reads' ledger rows")
    assert rows == {rid: (op, "grants_only_read") for rid, op in refused.items()}

    def receipted(ids: list[str]) -> list[str]:
        """The request ids among `ids` a read receipt names, in either receipt table."""
        rows = ch_client.query(
            " UNION ALL ".join(
                f"SELECT request_id FROM {table} WHERE org = {{org:String}}"
                " AND request_id IN {ids:Array(String)}"
                for table in ("loom.read_receipts", "loom.read_receipts_private")
            ),
            parameters={"org": org, "ids": ids},
        ).result_rows
        return [r[0] for r in rows]

    # Receipts are written for served items alone. The twin's read of the same key is
    # served, so once its receipt is in, a receipt a refused read wrote would be too.
    served = f"flags-{uuid.uuid4().hex}"
    assert _post(base, twin, "memory.get", fact, request_id=served).status_code == 200
    wait_until(lambda: receipted([served]) or None, max_wait=30, description="a served receipt")
    assert receipted(list(refused)) == []

    for op, body in (
        ("grants.create", {"org": org, "namespace": held, "subject": "bob", "role": "viewer"}),
        (
            "code.repo.set_access",
            {
                "org": org,
                "namespace": held,
                "classification": "restricted",
                "join_policy": "closed",
            },
        ),
        ("ops.capabilities", {}),
    ):
        r = _post(base, granter, op, body)
        assert r.status_code == 403, r.text[:300]
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_INSUFFICIENT", "grants_only")
    with httpx.Client(base_url=base, timeout=30.0) as c:
        download = c.get(
            "/v1/knowledge.download",
            params={"org": org, "namespace": held, "source_uri": "doc:1"},
            headers={"Authorization": f"Bearer {granter}"},
        )
    assert download.status_code == 403
    assert download.json()["detail"]["reason"] == "grants_only"
    who = _whoami(base, granter).json()
    assert who["bot_flags"] == "pending"
    assert who["flags"] == bot_flags.flags_out(BotFlags(grants_only=True), row=False)

    operator = mint_test_token(
        org=org, roles=["platform_admin"], subject="ops@example.com", is_service_account=False
    )
    with httpx.Client(base_url=base, timeout=30.0) as c:
        listed = c.post(
            "/v1/admin/bots.list", json={}, headers={"Authorization": f"Bearer {operator}"}
        )
    assert listed.status_code == 200, listed.text[:300]
    labels = {b["name"]: b["label"] for b in listed.json()["bots"] if b["org"] == org}
    assert labels == {names[0]: "grants only (max viewer)", names[1]: ""}


def test_the_fleet_reports_bot_flags_pending(control_plane_url: str, mint_test_token: Mint) -> None:
    token = mint_test_token(org=unique_org("bot-caps"), roles=["viewer"])
    r = _post(control_plane_url, token, "ops.capabilities", {})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["bot_flags"] == "pending"


def test_public_is_no_grant_subject(control_plane_url: str, mint_test_token: Mint) -> None:
    """Fails when a grant is written under the reserved subject `public`."""
    base, org, ns = control_plane_url, unique_org("bot-public"), f"team-{_hex()}"
    _stores(base, lambda ch: register_rows(ch, [_namespace(org, ns)]))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"])
    for subject in ("public", "Public"):
        r = _post(
            base,
            admin,
            "grants.create",
            {"org": org, "namespace": ns, "subject": subject, "role": "viewer"},
        )
        assert r.status_code == 422, r.text[:300]
        assert r.json()["detail"]["reason"] == "public_reserved"
    grants = _stores(base, lambda ch: stored_grants(ch, org))
    assert "public" not in {str(g["subject"]).lower() for g in grants}


def test_a_grant_an_older_account_named_public_holds_is_its_persons_until_revoked(
    control_plane_url: str, mint_test_token: Mint
) -> None:
    """Fails when a grant under the handle `public`, which an account made before the
    handle was reserved holds, stops serving its person's verified email before it is
    revoked, survives a revoke of that email, or when a new grant to the email is written
    under the handle."""
    base, org = control_plane_url, unique_org("bot-tie")
    team, other, email = f"team-{_hex()}", f"other-{_hex()}", f"x-{_hex()}@example.com"

    async def seed(ch: Any) -> None:
        account = _namespace(org, "home-public", owner="public", contact=email)
        await register_rows(ch, [account, _namespace(org, team), _namespace(org, other)])
        await grant_rows(ch, [_grant(org, team, "public", "writer")])

    _stores(base, seed)
    person = mint_test_token(
        org=org, namespaces=["*"], roles=["viewer"], subject=email, is_service_account=False
    )
    admin = mint_test_token(org=org, namespaces=[team, other], roles=["admin"])
    fact = {"org": org, "namespace": team, "agent": "itest", "memory_key": "fact/1"}
    wrote = _post(base, person, "memory.set", {**fact, "value": _FACT})
    assert wrote.status_code == 200, wrote.text[:300]
    revoked = _post(base, admin, "grants.revoke", {"org": org, "namespace": team, "subject": email})
    assert revoked.status_code == 200 and revoked.json()["revoked"] is True, revoked.text[:300]
    wait_until(
        lambda: _post(base, person, "memory.set", {**fact, "value": "x"}).status_code == 403,
        max_wait=30,
        description="the revoked grant refuses the write",
    )
    r = _post(
        base,
        admin,
        "grants.create",
        {"org": org, "namespace": other, "subject": email, "role": "viewer"},
    )
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "public_reserved"
    grants = _stores(base, lambda ch: stored_grants(ch, org))
    assert [g for g in grants if g["namespace"] == other] == []


@pytest.mark.slow
def test_self_signup_gives_no_account_the_name_public(control_plane_url: str) -> None:
    """Fails when self-signup makes an account whose login handle is the reserved
    subject `public`."""
    from server.identity.store import namespaces as namespaces_repo

    org = unique_org("bot-signup")
    signup = {
        "namespace": "public",
        "email": f"x-{_hex()}@example.com",
        "password": "a long sign-up passphrase",
        "ttl_days": 1,
    }
    with loom_server(
        "public-signup", {"LOOM_SELF_SIGNUP": "open", "LOOM_SELF_SIGNUP_ORG": org}
    ) as url:
        r = httpx.post(f"{url}/v1/auth/self-signup", json=signup, timeout=30.0)
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "public_reserved"
    assert _stores(control_plane_url, lambda ch: namespaces_repo.fetch_row(org, "public")) is None
