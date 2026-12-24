"""The world the worked example of docs/guides/migrate-agent-framework.md runs in: a fresh
org with a writer token on one namespace, the guide's fenced blocks, calls over HTTP and
over MCP on the connection the guide opens, and the report the example publishes."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from tests.integration._resources import past_rate_limit, unique_org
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
