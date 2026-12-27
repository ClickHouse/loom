"""A public client on a person's device, end to end: a Loom server of its own fetches the
client's metadata document from this test's https host on the loopback address
(`_public_client`), the person signs in with a password and approves the client, which
redeems the code with its PKCE verifier alone and refreshes with its client id alone.

- The code answers a refresh token beside the access token. A refresh rotates the pair:
  the new access token reads as the person through the bot (`client_kind` public, `act`,
  the same `delegation_id`), serves what both the bot and the person read and nothing
  either reads alone. The spent refresh token sent again is refused and ends the session:
  its access tokens and the rotated refresh token with it.
- A read under another person's audience is refused 403 `audience_not_permitted` over HTTP
  and MCP; the same read with no audience is served.
- Once the person revokes their consent, its access token is refused 401
  `delegation_required` over HTTP and in the MCP challenge, its refresh answers
  `invalid_grant` with that reason, and the person approves the client again after a new
  sign-in.
- An undeclared write through a refreshed token follows the person rules: it is stored, and
  its audit row names the person rule, the public client and its bot, where a bot's write
  that read nothing and declares nothing is refused.
- A client registered dynamically, with no client ID URL, gets the person's own token.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._public_client import (
    RETURN,
    DocumentHost,
    Flow,
    Person,
    document_host,
    public_client_server,
)
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.lite_differs(
    "starts a Loom server of its own beside the Lite one, whose store one process opens"
)

# Ordinary namespaces of each org: one the bot and the person both read, one each alone.
BOTH, BOT_ONLY, OWN_ONLY = "desk", "botside", "ownside"
_TIMEOUT_S = 30.0


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, DocumentHost]]:
    """A server that fetches public clients' metadata documents from this test's own https
    host on the loopback address, and that host."""
    with (
        document_host(tmp_path_factory.mktemp("client-metadata")) as host,
        public_client_server(host) as base,
    ):
        yield base, host


@dataclass(frozen=True)
class Desk:
    """An org with kim, a person who signs in with a password, and lee, another person of
    the org, who signs in by single sign-on, so an audience names her by her address; the
    public client `flow.client_id`, registered to the bot `bot`; and `mint`, which mints
    the server's tokens."""

    base: str
    org: str
    bot: str
    kim: Person
    lee: Person
    flow: Flow
    mint: Any

    def approved(self) -> dict[str, Any]:
        """The token answer for the code kim's approval of the client sends it."""
        page = self.flow.authorize(self.kim)
        assert page.status_code == 200, page.text[:600]
        return self.flow.tokens(self.flow.approve(page))

    def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        sent = {"org": self.org, **body}
        return httpx.post(f"{self.base}/v1/{op}", json=sent, headers=headers, timeout=_TIMEOUT_S)

    def mcp(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        """`op` called through MCP's `loom_op` tool."""
        arguments = {"op": op, "arguments": {"org": self.org, **body}}
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": arguments},
        }
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        return httpx.post(
            f"{self.base}/mcp?toolset=all", json=call, headers=headers, timeout=_TIMEOUT_S
        )

    def by_id(self, token: str, memory_id: str, **body: Any) -> httpx.Response:
        return self.post(token, "memory.get_by_id", {"memory_id": memory_id, **body})

    def whoami(self, token: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        r = httpx.get(f"{self.base}/v1/whoami", headers=headers, timeout=_TIMEOUT_S)
        assert r.status_code == 200 and r.json()["authenticated"] is True, r.text[:300]
        return dict(r.json())

    def canary(self, ns: str) -> tuple[str, str]:
        """A memory of `ns` a writer stored, declared as content from outside Loom: its id
        and the nonce it holds."""
        nonce = f"zqcanary{uuid.uuid4().hex[:10]}"
        writer = self.mint(org=self.org, namespaces=[ns], roles=["writer"], subject="sa:writer")
        body = {"namespace": ns, "agent": "a", "memory_key": f"rota_{nonce}", "labels": []}
        r = self.post(writer, "memory.set", {**body, "value": f"The rota code is {nonce}."})
        assert r.status_code == 200, r.text[:300]
        return str(r.json()["memory_id"]), nonce

    def session(self) -> str:
        """Kim's own sign-in session."""
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.kim.home],
                roles=["writer"],
                subject=self.kim.email,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )
        )


def _desk(
    site: tuple[str, DocumentHost],
    mint: Any,
    label: str,
    *,
    bot_roles: Mapping[str, str],
    kim_roles: Mapping[str, str],
) -> Desk:
    """A `Desk` in a new org, whose ordinary namespaces are those either mapping names: the
    bot registered at `bot_roles`, and kim granted `kim_roles`. Every row is written before
    the org's first call: the server reads its directory once and keeps it."""
    from server.core.ch import get_client

    base, host = site
    tag = uuid.uuid4().hex[:6]
    org = unique_org(f"pc-{label}")
    kim, lee = (Person(org, f"{n}-{tag}@example.com", f"home-{n}-{tag}") for n in ("kim", "lee"))
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    namespaces = [
        {
            "org": org,
            "namespace": ns,
            "owner_email": "owner@example.com",
            "description": "open",
            "active": True,
            "visibility": "private",
            "classification": "standard",
            "created_at": now,
            "updated_at": now,
        }
        for ns in sorted({*bot_roles, *kim_roles})
    ]
    grants = [
        {
            "org": org,
            "namespace": ns,
            "subject": kim.email,
            "role": role,
            "granted_at": now,
            "granted_by": "owner@example.com",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
        for ns, role in kim_roles.items()
    ]

    async def seed() -> None:
        await register_rows(get_client(), namespaces)
        sso = {**lee.account_row(), "password_hash": ""}
        await register_rows(get_client(), [kim.account_row(), sso])
        await grant_rows(get_client(), grants)

    _in_process.run(seed)
    bot, url = f"pc{tag}", host.publish(f"notes-{tag}")
    operator = mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    body = {
        "name": bot,
        "org": org,
        "namespace_roles": [f"{ns}={role}" for ns, role in bot_roles.items()],
        "public_client": True,
        "client_id_url": url,
    }
    r = httpx.post(
        f"{base}/v1/admin/bots.create",
        json=body,
        headers={"Authorization": f"Bearer {operator}"},
        timeout=_TIMEOUT_S,
    )
    assert r.status_code == 200 and r.json()["client_id"] == url, r.text[:300]
    return Desk(base, org, bot, kim, lee, Flow(base, url), mint)


def _receipt(ch_client: Any, org: str, key: str) -> dict[str, Any] | None:
    """The subject of the `memory.set` audit row of `key` in `org`, once it landed."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = 'memory.set'",
        parameters={"org": org},
    ).result_rows
    subjects = (json.loads(row[0]) for row in rows)
    return next((s for s in subjects if s.get("memory_key") == key), None)


def test_a_refresh_rotates_the_pair_and_reads_only_what_the_bot_and_the_person_both_read(
    site: tuple[str, DocumentHost], mint_test_token: Any
) -> None:
    desk = _desk(
        site,
        mint_test_token,
        "refresh",
        bot_roles={BOTH: "viewer", BOT_ONLY: "viewer"},
        kim_roles={BOTH: "viewer", OWN_ONLY: "viewer"},
    )
    canaries = {ns: desk.canary(ns) for ns in (BOTH, BOT_ONLY, OWN_ONLY)}
    first = desk.approved()
    assert first["refresh_token"], first
    turned = desk.flow.refresh(first["refresh_token"])
    assert turned.status_code == 200, turned.text[:300]
    second = turned.json()
    assert second["refresh_token"] != first["refresh_token"]
    token = second["access_token"]
    who = desk.whoami(token)
    assert (who["subject"], who["act"], who["client_kind"]) == (
        desk.kim.email,
        f"sa:{desk.bot}",
        "public",
    ), who
    assert who["delegation_id"] == desk.whoami(first["access_token"])["delegation_id"]

    memory_id, nonce = canaries[BOTH]
    served = desk.by_id(token, memory_id)
    assert served.status_code == 200 and served.json()["found"] is True, served.text[:300]
    assert nonce in served.text
    never = desk.by_id(token, str(uuid.uuid4()))
    for ns in (BOT_ONLY, OWN_ONLY):
        memory_id, nonce = canaries[ns]
        r = desk.by_id(token, memory_id)
        assert r.status_code == never.status_code, (ns, r.text[:300], never.text[:300])
        assert r.json().get("found") == never.json().get("found"), (ns, r.text[:300])
        assert nonce not in r.text, (ns, r.text[:300])

    # The spent token again: a copy is in other hands, so the session ends.
    replayed = desk.flow.refresh(first["refresh_token"])
    assert (replayed.status_code, replayed.json()["error"]) == (400, "invalid_grant")
    assert "access_token" not in replayed.json()
    ended = desk.flow.refresh(second["refresh_token"])
    assert (ended.status_code, ended.json()["error"]) == (400, "invalid_grant"), ended.text
    for access in (first["access_token"], token):
        r = desk.by_id(access, canaries[BOTH][0])
        assert r.status_code == 401 and r.json()["detail"]["reason"] == "revoked", r.text[:300]


def test_a_public_client_reads_for_no_other_person_over_either_transport(
    site: tuple[str, DocumentHost], mint_test_token: Any
) -> None:
    desk = _desk(
        site, mint_test_token, "audience", bot_roles={BOTH: "viewer"}, kim_roles={BOTH: "viewer"}
    )
    memory_id, nonce = desk.canary(BOTH)
    token = desk.approved()["access_token"]
    for_lee = {"memory_id": memory_id, "audience": f"user:{desk.lee.email}"}

    refused = desk.post(token, "memory.get_by_id", for_lee)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "audience_not_permitted", refused.text[:300]
    assert nonce not in refused.text
    over_mcp = desk.mcp(token, "memory.get_by_id", for_lee)
    assert over_mcp.status_code == 200, over_mcp.text[:300]
    result = over_mcp.json()["result"]
    assert result["isError"] is True, result
    assert result["structuredContent"]["reason"] == "audience_not_permitted", result
    assert nonce not in over_mcp.text

    own = desk.by_id(token, memory_id)
    assert own.status_code == 200 and own.json()["found"] is True, own.text[:300]
    assert nonce in own.text


def test_a_revoked_consent_asks_the_person_to_approve_the_client_again(
    site: tuple[str, DocumentHost], mint_test_token: Any
) -> None:
    desk = _desk(
        site, mint_test_token, "revoke", bot_roles={BOTH: "viewer"}, kim_roles={BOTH: "viewer"}
    )
    memory_id, _ = desk.canary(BOTH)
    tokens = desk.approved()
    token = tokens["access_token"]
    assert desk.by_id(token, memory_id).json()["found"] is True
    consent_id = desk.whoami(token)["delegation_id"]
    revoked = desk.post(desk.session(), "delegation.revoke", {"consent_id": consent_id})
    assert revoked.status_code == 200 and revoked.json()["revoked"] is True, revoked.text[:300]

    # The server that took the revocation refuses at once.
    refused = desk.by_id(token, memory_id)
    assert refused.status_code == 401, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "delegation_required", refused.text[:300]
    challenged = desk.mcp(token, "memory.get_by_id", {"memory_id": memory_id})
    assert challenged.status_code == 401, challenged.text[:300]
    challenge = challenged.headers["WWW-Authenticate"]
    assert 'error="invalid_token"' in challenge, challenge
    assert 'error_description="delegation_required: ' in challenge, challenge
    assert challenged.json()["error"]["data"]["reason"] == "delegation_required"

    refreshed = desk.flow.refresh(tokens["refresh_token"])
    assert refreshed.status_code == 400, refreshed.text[:300]
    answer = refreshed.json()
    assert (answer["error"], answer["reason"]) == ("invalid_grant", "delegation_required")
    assert "access_token" not in answer

    again = desk.approved()["access_token"]
    assert desk.whoami(again)["delegation_id"] != consent_id
    assert desk.by_id(again, memory_id).json()["found"] is True


def test_an_undeclared_write_through_a_refreshed_token_follows_the_persons_rules(
    site: tuple[str, DocumentHost], mint_test_token: Any, ch_client: Any
) -> None:
    desk = _desk(
        site, mint_test_token, "writer", bot_roles={BOTH: "writer"}, kim_roles={BOTH: "writer"}
    )
    turned = desk.flow.refresh(desk.approved()["refresh_token"])
    assert turned.status_code == 200, turned.text[:300]
    token = turned.json()["access_token"]
    key = f"standup_{uuid.uuid4().hex[:8]}"
    body = {"namespace": BOTH, "agent": "a", "memory_key": key, "value": "Standup moves to ten."}
    wrote = desk.post(token, "memory.set", body)
    # A bot's write that read nothing and declares nothing is refused `derivation_required`.
    assert wrote.status_code == 200, wrote.text[:300]
    assert (wrote.json()["label_checked"], wrote.json()["input_namespaces"]) == (True, [])
    receipt = wait_until(
        lambda: _receipt(ch_client, desk.org, key), max_wait=30, description="the write's receipt"
    )
    assert receipt is not None
    assert (receipt["writer_rule"], receipt["writer_kind"], receipt["act"]) == (
        "person",
        "public_client",
        f"sa:{desk.bot}",
    ), receipt


def test_a_client_registered_without_a_client_id_url_gets_the_persons_own_token(
    site: tuple[str, DocumentHost], mint_test_token: Any
) -> None:
    desk = _desk(
        site, mint_test_token, "own", bot_roles={BOTH: "viewer"}, kim_roles={BOTH: "viewer"}
    )
    registered = httpx.post(
        f"{desk.base}/oauth/register",
        json={"redirect_uris": [RETURN], "client_name": "notes"},
        timeout=_TIMEOUT_S,
    )
    assert registered.status_code == 201, registered.text[:300]
    flow = Flow(desk.base, registered.json()["client_id"])
    sent = flow.authorize(desk.kim)
    assert sent.status_code == 302, sent.text[:300]
    code = parse_qs(urlsplit(sent.headers["location"]).query)["code"][0]
    who = desk.whoami(flow.tokens(code)["access_token"])
    assert (who["subject"], who["act"]) == (desk.kim.email, ""), who
    assert not {"client_kind", "delegation_id", "ceiling"} & who.keys(), who
