# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An agent on the `context` toolset reads alike on every transport, through the real HTTP
router and MCP endpoint in this process, as a viewer of a namespace that holds a live
source registered on the test's own ClickHouse and one runbook document:

1. `tools/list` on `?toolset=context` holds `loom_search`, `loom_fetch`, `loom_query` and
   `loom_op`, in that order.
2. `loom_search` answers the runbook, the schema card of the table the source's operation
   reads, and the operation, whose `next` names `loom_query`.
3. `loom_fetch` with the runbook and the card returns both.
4. `loom_query` with the operation's `next` arguments returns its rows.
5. `loom_op` sends `insights.query` over a document set of the namespace, which counts its
   documents.
6. The same reads over HTTP, the Python SDK and `loom call` answer the same documents,
   items, rows and count as MCP. Each answer shape is compared in full by the read parity
   vectors (`test_read_op_parity`).
7. After 50 more sources of the namespace, `tools/list` is byte-identical.
8. A 2026-07-28 client lists byte-equal tools and gets the search answer a 2025-11-25
   client gets.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from server.live.domain.cards import card_address
from tests.integration._cli_in_process import answer_here, run_cli, served_by
from tests.integration._eventually import eventually
from tests.integration._live_targets import LiveTargets, live_targets, post, token  # noqa: F401
from tests.integration._mcp_revisions import in_session, opened, stateless
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import (  # noqa: F401 — fixture reuse
    API_ERRORS,
    CREDENTIAL,
    NAME,
    NAMESPACE,
    admin_token,
    in_thread,
    live_app,
    registered,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users and counts as the analyst user; chDB runs every statement as "
    "its one user"
)

CONTEXT = "?toolset=context"
TOOLS = ["loom_search", "loom_fetch", "loom_query", "loom_op"]
QUESTION = "error count for service api"
RUNBOOK = "runbooks/errors.md"
RUNBOOK_TEXT = "# Error triage\n\nThe error count for service api is read from the errors table.\n"
MORE_SOURCES = 50
COUNTED = {"sql": "SELECT count() FROM docs_all", "doc_sets": {"all": {}}}


def _documents(answer: dict[str, Any]) -> set[str]:
    return {h["source_uri"] for h in (answer.get("knowledge") or {}).get("results") or []}


def _operation(answer: dict[str, Any], address: str) -> dict[str, Any] | None:
    hits = (answer.get("catalog") or {}).get("results") or []
    return next(
        (h for h in hits if h.get("type") == "operation" and h.get("name") == address), None
    )


def _searched(address: str) -> Callable[[dict[str, Any]], Any]:
    return lambda answer: (_documents(answer), _operation(answer, address) is not None)


def _fetched(answer: dict[str, Any]) -> Any:
    items = answer["items"]
    return [item.get("found") for item in items], "errors table" in json.dumps(items[0])


def _rows(answer: dict[str, Any]) -> Any:
    return [
        (call["status"], [{k: str(v) for k, v in row.items()} for row in call.get("rows") or []])
        for call in answer["calls"]
    ]


def _count(answer: dict[str, Any]) -> int:
    [[documents]] = answer["rows"]
    return int(documents)


async def test_an_agent_reads_alike_on_every_transport_with_the_context_toolset(
    live_app: httpx.AsyncClient,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a step answers otherwise than the module docstring says."""
    from loom import Agent

    from server.core import background
    from server.knowledge.app import source_probes
    from server.settings import settings

    org = unique_org("context-journey")
    source = await registered(
        live_app,
        admin_token(mint_test_token, org),
        org,
        NAMESPACE,
        name=NAME,
        spec="spec_parity.json",
        targets=live_targets,
    )
    [address] = [op["address"] for op in source["operations"]]
    card = card_address(NAME, f"{live_targets.database}.errors")
    owner = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    runbook = {"org": org, "namespace": NAMESPACE, "source_uri": RUNBOOK, "content": RUNBOOK_TEXT}
    r = await post(live_app, owner, "knowledge.add", runbook)
    assert r.status_code == 200, r.text[:300]
    viewer = token(mint_test_token, org, NAMESPACE, "viewer")

    # 1. The listing.
    session = await opened(live_app, viewer, "journey", query=CONTEXT)
    listed = await in_session(live_app, viewer, session, "tools/list", {}, query=CONTEXT)
    assert [t["name"] for t in listed.json()["result"]["tools"]] == TOOLS

    async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        params = {"name": name, "arguments": arguments}
        r = await in_session(live_app, viewer, session, "tools/call", params, query=CONTEXT)
        result = r.json()["result"]
        assert result["isError"] is False, str(result)[:500]
        return dict(result["structuredContent"])

    # 2. One search finds the runbook, the card and the operation.
    search = {"query": QUESTION}

    async def found() -> dict[str, Any] | None:
        answer = await tool("loom_search", search)
        whole = {RUNBOOK, card} <= _documents(answer) and _operation(answer, address)
        return answer if whole else None

    searched = await eventually(found, max_wait=60, description="the runbook, card and operation")
    hit = _operation(searched, address)
    assert hit is not None and hit["next"]["tool"] == "loom_query", hit

    # 3. Both documents in one fetch.
    fetch = {"namespace": NAMESPACE, "items": [{"source_uri": RUNBOOK}, {"source_uri": card}]}
    fetched = await tool("loom_fetch", fetch)
    assert _fetched(fetched) == ([True, True], True), fetched

    # 4. The operation's rows, from the search's `next` as given.
    query = hit["next"]["arguments"]
    queried = await tool("loom_query", query)
    [(status, [row])] = _rows(queried)
    assert status == "ok" and row["service"] == "api" and int(row["n"]) == API_ERRORS, queried

    # 5. The count of a document set, through `loom_op`; the first probe of a set's form
    # may answer OVERLOADED with a retry.
    insights = {"namespace": NAMESPACE, **COUNTED}

    async def counted_once() -> dict[str, Any] | None:
        params = {"name": "loom_op", "arguments": {"op": "insights.query", "arguments": insights}}
        r = await in_session(live_app, viewer, session, "tools/call", params, query=CONTEXT)
        result = r.json()["result"]
        if result["isError"] and "OVERLOADED" in json.dumps(result["structuredContent"]):
            return None
        assert result["isError"] is False, str(result)[:500]
        return dict(result["structuredContent"])

    counted = await eventually(counted_once, max_wait=60, interval=1.0, description="the count")
    assert _count(counted) >= 2, counted

    # 6. Every other transport answers the same reads alike.
    reads: dict[str, tuple[dict[str, Any], dict[str, Any], Callable[[dict[str, Any]], Any]]] = {
        "search.query": ({"namespace": NAMESPACE, **search}, searched, _searched(address)),
        "knowledge.get": (fetch, fetched, _fetched),
        "live.query": (query, queried, _rows),
        "insights.query": (insights, counted, _count),
    }
    # The SDK and the CLI reach the app through `served_by` until the reads are done.
    with pytest.MonkeyPatch.context() as patched:
        answer_here(served_by(live_app), patched, tmp_path, token=viewer)
        for op, (arguments, shown, substance) in reads.items():
            body = {"org": org, **arguments}
            r = await post(live_app, viewer, op, body)
            assert r.status_code == 200, f"{op}: {r.text[:300]}"

            async def sdk(op: str = op, body: dict[str, Any] = body) -> dict[str, Any]:
                async with Agent(
                    org=org,
                    namespace=NAMESPACE,
                    agent="journey",
                    api_key=viewer,
                    base_url="http://test",
                ) as a:
                    answered: dict[str, Any] = await a.call(op, body)
                    return answered

            argv = ["call", op, "--data", json.dumps(body), "--org", org]
            code, printed, err = await run_cli(argv, capsys)
            assert code == 0, f"{op}: {err[:300]}"
            legs = {
                "http": r.json(),
                "python": await in_thread(sdk),
                "loom call": json.loads(printed),
            }
            seen = {leg: substance(answer) for leg, answer in legs.items()}
            assert seen == dict.fromkeys(legs, substance(shown)), op

    # 7. More sources leave the listing as it was.
    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    monkeypatch.setattr(settings, "knowledge_sources_max_per_namespace", MORE_SOURCES + 8)
    for i in range(MORE_SOURCES):
        body = {
            "org": org,
            "namespace": NAMESPACE,
            "name": f"notes-{i:02d}",
            "kind": "notion",
            "items": [{"type": "page", "id": str(uuid.uuid4())}],
            "credential": CREDENTIAL,
            "description": f"Team notes, part {i}.",
        }
        r = await post(live_app, owner, "knowledge.source.add", body)
        assert r.status_code == 200, r.text[:300]
    assert await background.drain_task_sets(timeout_s=120)
    again = await in_session(live_app, viewer, session, "tools/list", {}, query=CONTEXT)
    assert again.content == listed.content

    # 8. A stateless client lists and searches as the session client does.
    modern = await stateless(live_app, viewer, "tools/list", query=CONTEXT)
    assert modern.status_code == 200, modern.text[:300]
    assert json.dumps(modern.json()["result"]["tools"]) == json.dumps(
        listed.json()["result"]["tools"]
    )
    call = {"name": "loom_search", "arguments": search}
    asked = await stateless(live_app, viewer, "tools/call", call, query=CONTEXT)
    assert asked.status_code == 200 and asked.json()["result"]["isError"] is False, asked.text
    by_session = await tool("loom_search", search)
    assert _searched(address)(asked.json()["result"]["structuredContent"]) == _searched(address)(
        by_session
    )
