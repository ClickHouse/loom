"""What the required read receipt cases share (`audit_reads_required`): a namespace holding
three memories, the tokens of a bot and of a person who read them, the reads over HTTP and
MCP, the receipts a request left, the setting stored for a test and cleared after it, and
a receipt table that refuses every row. A bot's token is a service account's `sa:`
subject; a person's is a dashboard token (first party, no service account). The tokens
are signed with the secret this process and the server both read."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import unique_org

SETTING = "audit_reads_required"
WINDOW_SETTING = "audit_receipt_commit_ms"
AGENT = "itest"
MEMORIES = {
    "fact/launch": "the launch moved to friday",
    "fact/venue": "the offsite is at the harbor hall",
    "fact/owner": "the release train is run by the platform team",
}
KEY, VALUE = next(iter(MEMORIES.items()))
# A constraint no row passes: every insert into the receipt table is refused.
REFUSE = "ALTER TABLE loom.read_receipts ADD CONSTRAINT refuse_every_receipt CHECK 0"
ALLOW = "ALTER TABLE loom.read_receipts DROP CONSTRAINT IF EXISTS refuse_every_receipt"


def token(org: str, namespace: str, subject: str, *, role: str = "viewer") -> str:
    """A token of `subject` on `namespace`: a bot's for an `sa:` subject, a person's
    dashboard token otherwise."""
    bot = subject.startswith("sa:")
    return mint_token(
        subject=subject,
        org=org,
        namespaces=[namespace],
        roles=[role],
        ttl_seconds=600,
        is_service_account=bot,
        first_party=not bot,
    )


@dataclass(frozen=True)
class Readers:
    """A namespace on the server at `base` holding `MEMORIES`, and the tokens of a bot and
    a person who read them."""

    base: str
    org: str
    namespace: str
    bot: str
    person: str

    def post(self, bearer: str, op: str, body: dict[str, Any], request_id: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {bearer}"}
        if request_id:
            headers["X-Request-Id"] = request_id
        at = {"org": self.org, "namespace": self.namespace, "agent": AGENT}
        return httpx.post(
            f"{self.base}/v1/{op}", json={**at, **body}, headers=headers, timeout=30.0
        )

    def get(self, bearer: str, *, request_id: str = "") -> httpx.Response:
        """`memory.get` of `KEY` over HTTP, under `request_id` when given."""
        return self.post(bearer, "memory.get", {"memory_key": KEY}, request_id)

    def get_all(self, bearer: str, *, request_id: str = "") -> httpx.Response:
        """`memory.bulk_get` of every key of `MEMORIES` over HTTP."""
        return self.post(bearer, "memory.bulk_get", {"memory_keys": list(MEMORIES)}, request_id)

    def mcp_get(self, bearer: str) -> httpx.Response:
        """`memory.get` of `KEY` over MCP, which holds the answer under the reply budget
        and commits its receipts when the reply is fitted."""
        at = {"org": self.org, "namespace": self.namespace, "agent": AGENT, "memory_key": KEY}
        call = {"name": "loom_op", "arguments": {"op": "memory.get", "arguments": at}}
        return httpx.post(
            f"{self.base}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=30.0,
        )


def readers(base: str, label: str) -> Readers:
    """A fresh org and namespace on `base` holding `MEMORIES`, with a bot's and a person's
    tokens."""
    org, namespace = unique_org(label), f"team-{uuid.uuid4().hex[:6]}"
    writer = token(org, namespace, f"sa:writer-{uuid.uuid4().hex[:6]}", role="writer")
    for key, value in MEMORIES.items():
        r = httpx.post(
            f"{base}/v1/memory.set",
            json={
                "org": org,
                "namespace": namespace,
                "agent": AGENT,
                "memory_key": key,
                "value": value,
            },
            headers={"Authorization": f"Bearer {writer}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text[:300]
    bot = token(org, namespace, f"sa:b1-{uuid.uuid4().hex[:6]}")
    person = token(org, namespace, f"e-{uuid.uuid4().hex[:6]}@example.com")
    return Readers(base, org, namespace, bot, person)


def receipts(ch: Any, request_id: str) -> list[str]:
    """The item keys of the receipts `request_id` left, sorted."""
    rows = ch.query(
        "SELECT item_key FROM loom.read_receipts WHERE request_id = {id:String} ORDER BY item_key",
        parameters={"id": request_id},
    ).result_rows
    return [str(key) for (key,) in rows]


def commit_settings(ch: Any, request_id: str) -> list[dict[str, str]]:
    """The settings each insert into the receipt table that `request_id` sent ran under:
    system.query_log, where the request's query tag names its id, holds those that differ
    from the server's defaults, and the rest ran at their default."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    defaults = dict(ch.query("SELECT name, default FROM system.settings").result_rows)
    rows = ch.query(
        "SELECT Settings FROM system.query_log WHERE type = 'QueryFinish'"
        " AND query_kind = 'Insert' AND has(tables, 'loom.read_receipts')"
        " AND position(log_comment, {id:String}) > 0",
        parameters={"id": request_id},
    ).result_rows
    return [defaults | dict(sent) for (sent,) in rows]


def request_id(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:12]}"


def served(r: httpx.Response) -> None:
    assert r.status_code == 200 and VALUE in r.text, r.text[:300]


def refused(r: httpx.Response) -> None:
    """A covered read whose receipts were not stored: the retryable 503, nothing served."""
    assert r.status_code == 503, r.text[:300]
    assert r.headers["Retry-After"] == "5"
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"]) == (
        "BACKEND_UNAVAILABLE",
        "read_receipts_unavailable",
    )
    assert VALUE not in r.text


def mcp_refused(r: httpx.Response) -> None:
    data = r.json()["error"]["data"]
    assert (data["status"], data["reason"]) == (503, "read_receipts_unavailable"), data
    assert VALUE not in r.text


def operator(base: str) -> httpx.Client:
    """A platform admin's client of the server at `base`."""
    bearer = mint_token(
        subject="receipts-operator",
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        ttl_seconds=600,
    )
    return httpx.Client(base_url=base, timeout=30.0, headers={"Authorization": f"Bearer {bearer}"})


def store_setting(base: str, name: str, value: Any) -> httpx.Response:
    """Store `name`=`value` for the deployment at `base`, and wait until every process
    serves it; the answer, with its warnings."""
    with operator(base) as c:
        r = c.post("/v1/admin/settings.set", json={"name": name, "value": value})
    assert r.status_code == 200, r.text[:300]
    overrides_adopted_sync()
    return r


def clear_settings(base: str) -> None:
    """Clear `SETTING` and `WINDOW_SETTING` at `base`, and wait until every process serves
    their defaults."""
    with operator(base) as c:
        for name in (SETTING, WINDOW_SETTING):
            c.post("/v1/admin/settings.set", json={"name": name, "clear": True})
    overrides_adopted_sync()


@pytest.fixture
def receipts_required(control_plane_url: str) -> Iterator[Callable[[str, Any], None]]:
    """Call it with `SETTING` or `WINDOW_SETTING` and a value to store it for the
    deployment; both are cleared when the test ends."""

    def store(name: str, value: Any) -> None:
        store_setting(control_plane_url, name, value)

    try:
        yield store
    finally:
        clear_settings(control_plane_url)


@pytest.fixture
def refusing_receipts(ch_client: Any) -> Iterator[None]:
    """The receipt table refuses every row until the test ends."""
    ch_client.command(REFUSE)
    try:
        yield
    finally:
        ch_client.command(ALLOW)
