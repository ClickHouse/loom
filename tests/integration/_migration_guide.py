"""The worlds the examples of docs/guides/migrate-agent-framework.md run in.

The worked example's: a fresh org with a writer token on one namespace, the guide's fenced
blocks, calls over HTTP and over MCP on the connection the guide opens, and the report the
example publishes.

The audience example's (`conversation_world`), on the server in this process: three
people who sign in by single sign-on, the asker and a teammate in one group and an
outsider; three collections the asker made, one granted to the group, one the asker's
alone and one granted to everyone, each holding one document the query matches; and a
bot granted all three, registered for the group, with a token as the bot exchange mints
one.

`Spy` and `Refusing` wrap a client's inner transport, so the server under test still
answers: `Spy` records what each request sent and its answer, and rewrites the answers of
the ops it is told to; `Refusing` answers an op as the server answers an error, then
passes it through."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx

from server.core.errors import LoomServerError, classified
from tests.integration._resources import past_rate_limit, register_rows, unique_org
from tests.unit._docs_tables import section as page_section

ROOT = Path(__file__).resolve().parents[2]
GUIDE_PAGE = "docs/guides/migrate-agent-framework.md"
GUIDE = ROOT / GUIDE_PAGE
EXAMPLE = ROOT / "sdk/python/examples/migrate_agent_framework.py"
WORKED_EXAMPLE = "## Worked example"
# The report's length: a reply of 4,000 characters serves it in several pages.
REPORT_CHARS = 12_000

_FENCED = re.compile(r"^```(\S*)\n(.*?)^```", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True, slots=True)
class GuideWorld:
    base: str
    org: str
    namespace: str
    agent: str
    token: str


def load_example(name: str) -> ModuleType:
    """The example file as the module `name`, registered under it: a dataclass reads the
    module that defines it."""
    spec = importlib.util.spec_from_file_location(name, EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def guide_world(base: str, mint_test_token: Any) -> GuideWorld:
    """A fresh org and namespace, and a writer token that reaches that namespace alone."""
    org = unique_org("mig-guide")
    namespace = f"guide-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(
        org=org, namespaces=[namespace], roles=["writer"], subject="framework", ttl_seconds=1800
    )
    return GuideWorld(base, org, namespace, "framework", token)


def blocks(lang: str) -> list[str]:
    """The fenced blocks of `lang` in the guide's worked example, in page order."""
    fenced = _FENCED.findall(page_section(GUIDE, WORKED_EXAMPLE))
    return [body for tag, body in fenced if tag == lang]


async def _sent(url: str, **request: Any) -> httpx.Response:
    """The answer to a POST of `request` to `url`, past any rate limit."""
    async with httpx.AsyncClient(timeout=120) as client:
        return await past_rate_limit(lambda: client.post(url, **request))


async def call(world: GuideWorld, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The answer of `op` over HTTP in the world's namespace; any status but 200 fails."""
    payload = {"org": world.org, "namespace": world.namespace, **body}
    headers = {"Authorization": f"Bearer {world.token}"}
    r = await _sent(f"{world.base}/v1/{op}", json=payload, headers=headers)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


async def mcp_tool(
    world: GuideWorld,
    tool: str,
    arguments: dict[str, Any],
    *,
    toolset: str,
    reply_chars: int,
) -> dict[str, Any]:
    """The structured answer of `tool` on a connection opened with `?toolset=` and
    `?reply_chars=`. An error answer, or one that names an ignored argument, fails."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {
        "Authorization": f"Bearer {world.token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    query = {"toolset": toolset, "reply_chars": str(reply_chars)}
    r = await _sent(f"{world.base}/mcp", params=query, json=body, headers=headers)
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    result = r.json()["result"]
    assert result.get("isError") is not True, result
    answer = dict(result["structuredContent"])
    assert not answer.get("ignored_args"), answer["ignored_args"]
    return answer


def report_body() -> str:
    """A report of exactly `REPORT_CHARS` characters, the same on every call: numbered
    paragraphs."""
    text = "\n\n".join(
        f"Shard {n}: the upload failed once and was retried after five minutes."
        for n in range(1, REPORT_CHARS // 40)
    )
    head = text[:REPORT_CHARS].rstrip()
    return head + "." * (REPORT_CHARS - len(head))


# The audience example's server: the base URL of the server in this process.
SERVED = "http://test"
# What every document of the conversation world holds, and so what the query matches.
PHRASE = "quarterly renewal plan"
# Each collection's document, by role: its title and address. No digit in either: a post
# holds them, and no post may hold a digit run a count could be.
DOCUMENTS = {
    "shared": ("Team renewal notes", "docs/team-renewal.md"),
    "restricted": ("Board renewal draft", "docs/board-renewal.md"),
    "handbook": ("Renewal handbook", "docs/renewal-handbook.md"),
}


@dataclass(frozen=True, slots=True)
class ConversationWorld:
    client: httpx.AsyncClient  # the server in this process
    org: str
    asker: str  # a member of the group, by verified email
    teammate: str  # a member of the group
    outsider: str  # outside the group
    group: str  # group:<id>
    shared: str  # granted to the group
    restricted: str  # the asker's alone
    handbook: str  # granted to everyone
    bot_token: str
    asker_token: str

    def title(self, role: str) -> str:
        return DOCUMENTS[role][0]

    def uri(self, role: str) -> str:
        return DOCUMENTS[role][1]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _email(user: str) -> str:
    return f"{user.removeprefix('user:')}@example.com"


async def _account(org: str, user: str) -> None:
    """A single sign-on account: its handle the user id `user` (`user:<id>`), its verified
    email `<id>@example.com`."""
    from server.core.ch import get_client

    now = _now()
    row = {
        "org": org,
        "namespace": f"home-{uuid.uuid4().hex[:6]}",
        "owner_email": user,
        "contact_email": _email(user),
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])


async def _group(org: str, group: str, members: list[str]) -> None:
    """The group as single sign-on provisions it, its members by user id."""
    from server.identity.app import scim_groups

    group_id = group.removeprefix("group:")
    row = scim_groups.group_row(
        org, group_id, display_name=group_id, external_id="", members=members
    )
    await scim_groups._write(row, event="scim.group.create", actor="scim")


async def _bot(org: str, name: str, namespaces: list[str], group: str) -> str:
    """The bot `name`, a viewer of `namespaces` registered for `group`, and a token as the
    bot exchange mints one: its namespace roles and no other."""
    from server.auth import machines
    from server.auth.jwt import mint_token
    from server.identity.app import account_admin

    bot = account_admin.bot_from(
        name=name,
        org=org,
        namespace_roles=[f"{ns}=viewer" for ns in namespaces],
        public_key_pem=machines.generate_key()[1].decode(),
        audience_groups=[group],
    )
    await account_admin.create_bot(bot, by="migration-guide", replace=False)
    return mint_token(
        subject=f"sa:{name}",
        org=org,
        namespaces=namespaces,
        roles=[],
        ns_roles=dict.fromkeys(namespaces, "viewer"),
        ttl_seconds=600,
        is_service_account=True,
    )


async def served_call(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> dict[str, Any]:
    """The answer of `op` on the server in this process; any status but 200 fails."""
    r = await client.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


async def conversation_world(client: httpx.AsyncClient) -> ConversationWorld:
    """A fresh org, as the module docstring describes, on the server `client` reaches."""
    from server.auth.jwt import mint_token

    org, tag = unique_org("mig-guide-audience"), uuid.uuid4().hex[:6]
    asker, teammate, outsider = (f"user:{name}{tag}" for name in ("pat", "tia", "oli"))
    for user in (asker, teammate, outsider):
        await _account(org, user)
    group = f"group:team{tag}"
    await _group(org, group, [asker, teammate])
    # A sign-in names the person by their verified email.
    asker_token = mint_token(
        subject=_email(asker),
        org=org,
        namespaces=["*"],
        roles=["writer"],
        ttl_seconds=1800,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
    )
    names = {role: f"col-{role}-{tag}" for role in DOCUMENTS}
    bot = f"helper{tag}"
    # The bot reads each collection by a grant of its own; the group and everyone read one.
    grants = {"shared": group, "handbook": "everyone"}
    for role, ns in names.items():
        await served_call(client, asker_token, "collection.create", {"org": org, "namespace": ns})
        for subject in (f"sa:{bot}", *([grants[role]] if role in grants else [])):
            grant = {"org": org, "namespace": ns, "subject": subject, "role": "viewer"}
            await served_call(client, asker_token, "grants.create", grant)
        title, uri = DOCUMENTS[role]
        doc = {"org": org, "namespace": ns, "source_uri": uri, "title": title}
        await served_call(
            client, asker_token, "knowledge.upsert", {**doc, "content": f"{title}: {PHRASE}."}
        )
    bot_token = await _bot(org, bot, list(names.values()), group)
    return ConversationWorld(
        client=client,
        org=org,
        asker=_email(asker),
        teammate=_email(teammate),
        outsider=_email(outsider),
        group=group,
        bot_token=bot_token,
        asker_token=asker_token,
        **names,
    )


# Response headers a rebuilt response sets again from its body.
_REBUILT = frozenset({"content-length", "content-encoding", "transfer-encoding"})


def _op(request: httpx.Request) -> str:
    return request.url.path.rsplit("/", 1)[-1]


@dataclass
class Spy(httpx.AsyncBaseTransport):
    """Wraps a client's inner transport: records the op and the `headers` of each request
    in `calls` and each answer by op in `answers`, and answers an op of `rewrites` with
    its answer passed through the rewrite."""

    inner: httpx.AsyncBaseTransport
    headers: tuple[str, ...] = ("X-Loom-Audience", "Idempotency-Key")
    calls: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    answers: dict[str, list[Any]] = field(default_factory=dict)
    rewrites: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = field(default_factory=dict)

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        op = _op(request)
        sent = {h: request.headers[h] for h in self.headers if h in request.headers}
        self.calls.append((op, sent))
        response = await self.inner.handle_async_request(request)
        raw = await response.aread()
        answer = json.loads(raw) if raw else None
        if op in self.rewrites and response.status_code == 200:
            answer = self.rewrites[op](answer)
            raw = json.dumps(answer).encode()
        self.answers.setdefault(op, []).append(answer)
        kept = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in _REBUILT]
        return httpx.Response(response.status_code, headers=kept, content=raw)


@dataclass
class Refusing(httpx.AsyncBaseTransport):
    """Wraps a client's inner transport: answers the first `times` requests of `op` (every
    one when None) with `error` as the server answers it, body and headers, then passes
    them through. `attempts` holds when each request of `op` came and the
    `Idempotency-Key` it carried."""

    inner: httpx.AsyncBaseTransport
    op: str
    error: LoomServerError
    times: int | None = 1
    refused: int = 0
    attempts: list[tuple[float, str]] = field(default_factory=list)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _op(request) != self.op:
            return await self.inner.handle_async_request(request)
        self.attempts.append((time.monotonic(), request.headers.get("Idempotency-Key", "")))
        if self.times is not None and self.refused >= self.times:
            return await self.inner.handle_async_request(request)
        self.refused += 1
        status = self.error.status_code
        detail = classified(self.error.to_detail(), status)
        return httpx.Response(status, json={"detail": detail}, headers=self.error.headers())
