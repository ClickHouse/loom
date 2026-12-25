"""knowledge.get with `fresh` against the stores: a namespace's synced copy of a page is read
from its source through the source's sealed credential and answered beside the stored
copy, with no read of the page's text; the read leaves one `live.leg` audit row naming
the source, its credential mode and the document, and no table holds what the source
returned; a credential, a comment or a tag character the source holds now reaches no
reader, an agent or a person reading hidden passages; a document a person wrote answers
`no_binding` with no read of any source; a source that refuses for its rate answers
`rate_limited`; and against a running server, `loom docs cat --fresh` and the Python
client's `get_many(fresh=True)` send `items` and `fresh` in one call, as the request
ledger records it, each document answering its outcome."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration.fixtures_live import CREDENTIAL, STORED, fresh_item

pytestmark = pytest.mark.usefixtures("ch_target_required")

ROOT = Path(__file__).resolve().parents[2]
CLOUD = "AKIA" + "Q7" * 8  # a cloud key's shape, which the screen masks
TAG = chr(0xE0041)  # a tag character, which the screen removes


def _rows(ch_client: Any, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    return list(ch_client.query(sql, parameters=params).result_rows)


async def _leg_rows(ch_client: Any, org: str, namespace: str) -> list[dict[str, Any]]:
    """The `live.leg` audit rows of `namespace`, once ClickHouse took them."""
    for _ in range(100):
        rows = _rows(
            ch_client,
            "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'live.leg'",
            org=org,
            ns=namespace,
        )
        if rows:
            return [json.loads(subject) for (subject,) in rows]
        await asyncio.sleep(0.1)
    return []


def _page_now(
    monkeypatch: pytest.MonkeyPatch, title: str, text: str
) -> tuple[list[Any], list[str]]:
    """The page as its source holds it now, edited since the sync: `title`, and `text`
    for a read of its blocks. Returns the credentials the page was read with and the
    pages whose blocks were read."""
    from server.clients import notion

    read_with: list[Any] = []
    blocks_read: list[str] = []

    async def page(token: Any, asked: str) -> dict[str, Any]:
        read_with.append(token)
        rich = [{"plain_text": title}]
        properties = {"Name": {"type": "title", "title": rich}}
        return {"last_edited_time": "2026-03-01T09:00:00.000Z", "properties": properties}

    async def page_blocks(token: Any, asked: str, **_: Any) -> list[dict[str, Any]]:
        blocks_read.append(asked)
        return [{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": text}]}}]

    monkeypatch.setattr(notion, "page", page)
    monkeypatch.setattr(notion, "page_blocks", page_blocks)
    return read_with, blocks_read


async def test_a_synced_page_answers_its_source_now_and_no_table_keeps_it(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import set_query_tag
    from server.knowledge.store import sources as sources_store
    from tests.fixtures.live.canary import tables_holding

    set_query_tag("test.knowledge_get_fresh")
    org, ns = unique_org("get-fresh"), "get-fresh"
    canary = f"canary-{uuid.uuid4().hex}"
    read_with, blocks_read = _page_now(
        monkeypatch, f"Plan {canary}", f"The plan moved: {canary} opens the east wing."
    )
    async with fresh_item(mint_test_token, monkeypatch, org, ns) as (client, headers, uri):
        body = {"org": org, "namespace": ns, "source_uri": uri, "fresh": True}
        response = await client.post("/v1/knowledge.get", headers=headers, json=body)
        plain = await client.post(
            "/v1/knowledge.get", headers=headers, json={**body, "fresh": False}
        )
        source = await sources_store.get_source(org, ns, "pages")

    assert response.status_code == 200, response.text
    out = response.json()
    assert out["content"] == STORED and "fresh_unavailable" not in out
    live = out["fresh"]
    assert (live["state"], live["changed"]) == ("present", True) and "text" not in live
    assert live["title"] == f"Plan {canary}"
    assert plain.status_code == 200 and "fresh" not in plain.json()
    assert read_with == [CREDENTIAL] and blocks_read == []
    assert source is not None
    [leg] = await _leg_rows(ch_client, org, ns)
    assert (leg["operation_id"], leg["locators"]) == ("notion", [uri])
    assert (leg["source_id"], leg["credential_mode"]) == (source.source_id, "service")
    assert tables_holding(ch_client, canary) == []


async def test_what_the_source_holds_now_is_served_as_the_screen_serves_it(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credential, an HTML comment and a tag character in the page as its source holds it
    now reach neither an agent nor a person who reads hidden passages over HTTP: its text
    is not read, and its title is masked as a write masks one."""
    org, ns = unique_org("get-fresh-screen"), "get-fresh-screen"
    _, blocks_read = _page_now(
        monkeypatch, f"Key {CLOUD} A{TAG}B", f"Key {CLOUD} <!-- a hidden note --> A{TAG}B"
    )
    person = mint_test_token(
        org=org, namespaces=["*"], roles=["writer"], subject="ana", is_service_account=False
    )
    async with fresh_item(mint_test_token, monkeypatch, org, ns) as (client, agent, uri):
        body = {"org": org, "namespace": ns, "source_uri": uri, "fresh": True}
        answers = [
            await client.post("/v1/knowledge.get", headers=agent, json=body),
            await client.post(
                "/v1/knowledge.get",
                headers={"Authorization": f"Bearer {person}"},
                json={**body, "include_hidden": True},
            ),
        ]

    assert blocks_read == []
    for response in answers:
        assert response.status_code == 200, response.text
        live = response.json()["fresh"]
        assert "text" not in live
        assert live["title"] == "Key [secret removed: cloud_key] AB"
        assert CLOUD not in response.text and TAG not in response.text
        assert "hidden note" not in response.text


async def test_an_uploaded_document_answers_no_binding_and_reads_no_source(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import notion

    org, ns = unique_org("get-fresh-upload"), "get-fresh-upload"
    monkeypatch.setattr(notion, "page", AsyncMock(side_effect=AssertionError("read")))
    async with fresh_item(mint_test_token, monkeypatch, org, ns) as (client, headers, _):
        added = await client.post(
            "/v1/knowledge.add",
            headers=headers,
            json={"org": org, "namespace": ns, "source_uri": "docs/notes.md", "content": STORED},
        )
        assert added.status_code == 200, added.text
        body = {"org": org, "namespace": ns, "source_uri": "docs/notes.md", "fresh": True}
        response = await client.post("/v1/knowledge.get", headers=headers, json=body)

    assert response.status_code == 200, response.text
    out = response.json()
    assert (out["content"], out["fresh_unavailable"]) == (STORED, "no_binding")
    assert "fresh" not in out
    assert await _leg_rows(ch_client, org, ns) == []


async def test_a_source_that_refuses_for_its_rate_answers_rate_limited(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import notion

    org, ns = unique_org("get-fresh-rate"), "get-fresh-rate"
    monkeypatch.setattr(
        notion, "page", AsyncMock(side_effect=notion.RateLimited("slow down", status=429))
    )
    async with fresh_item(mint_test_token, monkeypatch, org, ns) as (client, headers, uri):
        body = {"org": org, "namespace": ns, "source_uri": uri, "fresh": True}
        response = await client.post("/v1/knowledge.get", headers=headers, json=body)

    assert response.status_code == 200, response.text
    out = response.json()
    assert (out["content"], out["fresh_unavailable"]) == (STORED, "rate_limited")


def _cat_fresh(base: str, token: str, org: str, ns: str, uris: list[str]) -> list[Any]:
    """What `loom docs cat <uris> --fresh --json` prints, run as a user runs it."""
    env = {
        **os.environ,
        "LOOM_API_KEY": token,
        "LOOM_BASE_URL": base,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }
    argv = [sys.executable, "-m", "loom", "docs", "cat", *uris, "--fresh", "--json"]
    argv += ["--org", org, "--namespace", ns]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=300, cwd=ROOT)
    assert done.returncode == 0, done.stderr[-2000:]
    return list(json.loads(done.stdout))


async def _get_many_fresh(base: str, token: str, org: str, ns: str, uris: list[str]) -> Any:
    from loom import Agent

    async with Agent(org=org, namespace=ns, agent="reader", api_key=token, base_url=base) as agent:
        return await agent.knowledge.get_many([{"source_uri": uri} for uri in uris], fresh=True)


async def test_the_cli_and_the_python_client_send_items_and_fresh(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when `loom docs cat a b --fresh --json` or `get_many(..., fresh=True)` reads
    the documents in more than one call or without `fresh`, as the request ledger's `args`
    record each call, or when a document does not answer its outcome: `no_binding` for a
    document an agent added."""
    from server.auth.jwt import mint_token

    org, ns = unique_org("get-fresh-surfaces"), f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_token(
        subject="fresh-surfaces", org=org, namespaces=[ns], roles=["writer"], ttl_seconds=1800
    )
    uris = ["docs/east.md", "docs/west.md"]
    for uri in uris:
        body = {"org": org, "namespace": ns, "source_uri": uri, "content": STORED}
        added = past_rate_limit_sync(
            lambda body=body: httpx.post(
                f"{control_plane_url}/v1/knowledge.add",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        )
        assert added.status_code == 200, added.text

    printed = _cat_fresh(control_plane_url, token, org, ns, uris)
    answer = await _get_many_fresh(control_plane_url, token, org, ns, uris)
    for items in (printed, answer["items"]):
        outcomes = [(i["source_uri"], i.get("fresh_unavailable"), i["content"]) for i in items]
        assert outcomes == [(uri, "no_binding", STORED) for uri in uris], items

    def ledger() -> list[dict[str, str]]:
        rows = ch_client.query(
            "SELECT args FROM loom.agent_events WHERE org = {org:String} "
            "AND operation = 'knowledge.get'",
            parameters={"org": org},
        ).result_rows
        read = [dict(args) for (args,) in rows if dict(args).get("fresh") == "true"]
        return read if len(read) == 2 else []

    for args in wait_until(ledger, description="the two reads' ledger rows"):
        assert (args["items"], args["out_fresh"]) == ("2", "no_binding=2"), args
