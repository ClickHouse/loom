"""Reads the SDK makes on its own, over HTTP against a server that requires sign-in.
`Agent.automatic_read` sends the client's `automatic_per_item` with the automatic read
mark: at `"own"`, the default, and at `False` a knowledge search serves no mirrored copy
and counts the one the reader's list admits, which a knowledge reader warns of once; at
`True` it serves the copy to that reader alone. A previous release's SDK, which sends
neither, is still served the copy, and a search hit's `next` it replays as given, as an
MCP client replays one, reads the copy whole; the reader the copy's list leaves out is
answered as for a missing document. LangChain's knowledge retriever, which needs the
`langchain` extra, reads the same way when an application or a model's tool calls it.

A search that served the copy is a read of it: the reader's personal agent token then
writes into the namespace, which a reader the copy's list leaves out reads too, and the
write is kept in the reader's own scope. After a search that served no copy the write is
stored for every reader of the namespace."""

from __future__ import annotations

import os
import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration.fixtures.access import previous_build


@dataclass(frozen=True)
class _Copy:
    """A namespace holding one mirrored copy whose list names `owner` alone, and tokens
    of `owner` and of `outsider`, who reads the namespace and not the copy."""

    base: str
    org: str
    namespace: str
    secret: str
    owner: str
    outsider: str


def _per_item(answer: dict[str, Any]) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or [] if e["field"] == "include_per_item"]
    assert len(found) <= 1, found
    return found[0] if found else None


def _entry(requested: Any, items: str, rows: str, left_out: int) -> dict[str, Any]:
    return {
        "field": "include_per_item",
        "requested": requested,
        "served": {"items": items, "rows": rows},
        "setting": None,
        "reason": "left_out",
        "left_out": left_out,
    }


@asynccontextmanager
async def _mirrored_copy(label: str) -> AsyncIterator[_Copy]:
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.jwt import mint_token
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy as mirrored

    assert settings.auth_actually_required(), "Run signed mirror HTTP cases in the auth-on profile"
    org, namespace = unique_org(label), "team"
    secret = f"the vault code {uuid4().hex} opens the east archive"

    def person(subject: str) -> str:
        return mint_token(
            subject,
            org,
            [namespace],
            ["viewer"],
            ttl_seconds=600,
            is_service_account=False,
            session_id=str(uuid4()),
        )

    ch = get_client()
    set_query_tag("test.sdk_per_item_recall")
    try:
        await ch.connect()
        await mirrored.install(
            org, namespace, secret, AccessList(owner="source-owner"), embed=secret
        )
        yield _Copy(base, org, namespace, secret, person("source-owner"), person("outsider"))
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


class _Reader:
    """A knowledge reader of the SDK's integrations, as `per_item.warn_left_out` sees it."""


async def test_an_automatic_knowledge_search_serves_a_mirrored_copy_only_when_the_client_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom import Agent, LoomPerItemWarning, per_item

    monkeypatch.setattr(per_item, "_WARNED", set())
    async with _mirrored_copy("sdk-per-item-recall") as copy:
        answers: list[dict[str, Any]] = []

        async def search(token: str, **options: Any) -> tuple[list[str], dict[str, Any] | None]:
            async with Agent(
                org=copy.org,
                namespace=copy.namespace,
                agent="reader",
                base_url=copy.base,
                api_key=token,
                **options,
            ) as agent:
                answer = await agent.automatic_read(
                    "knowledge.search", {"query": copy.secret, "namespace_scope": "this"}
                )
            answers.append(answer)
            return [hit["content"] for hit in answer["results"]], _per_item(answer)

        # The default sends "own": no copy, and the one the owner may read counted.
        found, entry = await search(copy.owner)
        assert copy.secret not in found
        assert entry == _entry("own", "none", "own", 1)
        # The outsider's answer reads the same, with nothing the outsider may read left out.
        found, entry = await search(copy.outsider)
        assert copy.secret not in found
        assert entry == _entry("own", "none", "own", 0)
        # A reader warns of the owner's answer, once a process, and never of the outsider's.
        owners, outsiders = answers
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for answer in (outsiders, owners, owners):
                per_item.warn_left_out(_Reader(), answer)
        said = [str(w.message) for w in caught if issubclass(w.category, LoomPerItemWarning)]
        assert len(said) == 1 and said[0].startswith("_Reader left out 1 document you may read")
        assert "automatic_per_item=True" in said[0]

        found, entry = await search(copy.owner, automatic_per_item=False)
        assert copy.secret not in found
        assert entry == _entry(False, "none", "none", 1)

        # Asked, the read serves the copy under its list, within the recall limit, which
        # admits it here: nothing is left out, and the outsider is still served none.
        found, entry = await search(copy.owner, automatic_per_item=True)
        assert copy.secret in found
        assert entry == _entry(True, "admitted", "admitted", 0)
        found, _ = await search(copy.outsider, automatic_per_item=True)
        assert copy.secret not in found


async def _earlier_search(
    client: httpx.AsyncClient, copy: _Copy, token: str
) -> tuple[list[str], dict[str, Any] | None]:
    """`token`'s knowledge search as a previous release's SDK sends it, with no
    `include_per_item` and no mark: the hits' text and the answer's per-item entry."""
    response = await client.post(
        "/v1/knowledge.search",
        json={
            "org": copy.org,
            "namespace": copy.namespace,
            "agent": "reader",
            "query": copy.secret,
            "namespace_scope": "this",
        },
        headers={"Authorization": "Bearer " + token, "X-Loom-SDK": previous_build("loom-py")},
    )
    assert response.status_code == 200, response.text[:400]
    answer = response.json()
    return [hit["content"] for hit in answer["results"]], _per_item(answer)


async def test_a_previous_release_s_search_is_still_served_the_copy() -> None:
    """A previous release's SDK sends no `include_per_item` and no mark: its knowledge
    search is an earlier client's read, served every copy the caller's list admits."""
    async with _mirrored_copy("sdk-per-item-earlier") as copy:
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:
            found, entry = await _earlier_search(client, copy, copy.owner)
        assert copy.secret in found
        assert entry == _entry(None, "admitted", "own", 0)


async def _grant_readers(copy: _Copy) -> None:
    """The owner's writer grant on the namespace, which the owner's agent token takes,
    and the outsider's viewer grant: a reader of the namespace the copy's list leaves
    out."""
    from server.core.ch import get_client
    from tests.integration._resources import grant_row, grant_rows

    rows = [
        grant_row(copy.org, copy.namespace, "source-owner", "writer"),
        grant_row(copy.org, copy.namespace, "outsider", "viewer"),
    ]
    await grant_rows(get_client(), [{**row, "revoked_at": None} for row in rows])


async def _agent_token(client: httpx.AsyncClient, copy: _Copy) -> str:
    """A personal agent token of the copy's owner, made from a new sign-in session as
    `loom token create --personal` makes one, so its reads and writes go under a writer
    identity no other read of the case shares."""
    from server.auth.jwt import mint_token

    signed_in = mint_token(
        "source-owner",
        copy.org,
        [copy.namespace],
        ["writer"],
        ttl_seconds=600,
        is_service_account=False,
        session_id=f"sign-in-{uuid4().hex}",
        first_party=True,
    )
    response = await client.post(
        "/v1/me/personal_tokens.create",
        json={"name": f"agent-{uuid4().hex[:8]}", "namespaces": [copy.namespace], "ttl_days": 1},
        headers={"Authorization": "Bearer " + signed_in},
    )
    assert response.status_code == 200, response.text[:400]
    return str(response.json()["token"])


async def _write_after(
    client: httpx.AsyncClient, copy: _Copy, token: str, key: str
) -> dict[str, Any] | None:
    """`token`'s `memory.set` of `key` into the namespace, made right after its search:
    the answer's `withheld`, None for a write stored for every reader. A stored write is
    read by the outsider; a kept one is not, even asked under its person."""
    body = {"org": copy.org, "namespace": copy.namespace, "agent": "reader", "memory_key": key}
    response = await client.post(
        "/v1/memory.set",
        json={**body, "value": "The east archive opens at nine."},
        headers={"Authorization": "Bearer " + token},
    )
    assert response.status_code == 200, response.text[:400]
    withheld: dict[str, Any] | None = response.json()["withheld"]
    kept_in = withheld["kept_in"] if withheld else {"user_id": "-"}
    assert kept_in is not None, withheld  # a labelled write is kept in no scope
    read = await client.post(
        "/v1/memory.get",
        json={**body, "user_id": kept_in["user_id"]},
        headers={"Authorization": "Bearer " + copy.outsider},
    )
    assert read.status_code == 200, read.text[:400]
    assert read.json()["found"] is (withheld is None), read.text[:400]
    return withheld


def _kept_for_the_owner(copy: _Copy) -> dict[str, Any]:
    return {"namespace": copy.namespace, "user_id": "source-owner"}


async def test_a_write_after_an_automatic_search_is_kept_when_it_served_the_copy() -> None:
    """The owner's personal agent searches through `automatic_read`, then writes into the
    namespace. At `True` the search served the copy, a read of it, so the write is kept
    under the owner's user; at `"own"` and `False` it served none, and the write is
    stored for every reader of the namespace."""
    from loom import Agent

    async with _mirrored_copy("sdk-per-item-write") as copy:
        await _grant_readers(copy)
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:
            for setting, served in ((True, True), ("own", False), (False, False)):
                token = await _agent_token(client, copy)
                async with Agent(
                    org=copy.org,
                    namespace=copy.namespace,
                    agent="reader",
                    base_url=copy.base,
                    api_key=token,
                    automatic_per_item=setting,
                ) as agent:
                    answer = await agent.automatic_read(
                        "knowledge.search", {"query": copy.secret, "namespace_scope": "this"}
                    )
                found = [hit["content"] for hit in answer["results"]]
                assert (copy.secret in found) is served, setting
                withheld = await _write_after(client, copy, token, f"archive-hours-{setting}")
                if served:
                    assert withheld is not None, setting
                    assert withheld["reason"] == "derived_from_mirror", withheld
                    assert withheld["kept_in"] == _kept_for_the_owner(copy), withheld
                else:
                    assert withheld is None, (setting, withheld)


async def test_a_write_after_a_previous_release_s_search_is_kept_for_its_person() -> None:
    """A previous release's SDK is served the copy, and that read attributes the write
    the same token makes after it: kept under the owner's user."""
    async with _mirrored_copy("sdk-per-item-earlier-write") as copy:
        await _grant_readers(copy)
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:
            token = await _agent_token(client, copy)
            found, _ = await _earlier_search(client, copy, token)
            assert copy.secret in found
            withheld = await _write_after(client, copy, token, "archive-hours")
        assert withheld is not None
        assert withheld["reason"] == "derived_from_mirror", withheld
        assert withheld["kept_in"] == _kept_for_the_owner(copy), withheld


async def test_a_knowledge_retriever_serves_the_copy_only_when_the_client_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LangChain's knowledge retriever, called by the application and through
    `create_retriever_tool`: at the default it serves no copy and warns once; built with
    `automatic_per_item=True` it serves the copy to the reader its list names."""
    pytest.importorskip("langchain_core", reason="needs the langchain extra")
    from langchain_core.tools.retriever import create_retriever_tool
    from loom import Agent, LoomPerItemWarning, per_item
    from loom.integrations.langchain import LoomKnowledgeRetriever

    monkeypatch.setattr(per_item, "_WARNED", set())
    async with _mirrored_copy("sdk-per-item-retriever") as copy:

        async def retrieved(**options: Any) -> tuple[list[str], str]:
            async with Agent(
                org=copy.org,
                namespace=copy.namespace,
                agent="reader",
                base_url=copy.base,
                api_key=copy.owner,
                **options,
            ) as agent:
                retriever = LoomKnowledgeRetriever(agent=agent, k=5)
                docs = await retriever.ainvoke(copy.secret)
                tool = create_retriever_tool(retriever, "search_documents", "Search documents.")
                said = await tool.ainvoke({"query": copy.secret})
            return [doc.page_content for doc in docs], str(said)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            docs, said = await retrieved()
        assert copy.secret not in docs and copy.secret not in said
        warned = [str(w.message) for w in caught if issubclass(w.category, LoomPerItemWarning)]
        assert len(warned) == 1
        assert warned[0].startswith("LoomKnowledgeRetriever left out 1 document you may read")

        docs, said = await retrieved(automatic_per_item=True)
        assert copy.secret in docs and copy.secret in said


async def test_a_hits_next_replayed_as_given_reads_the_copy_whole() -> None:
    """Fails when the previous release's SDK over HTTP, or an MCP client, replaying a
    search hit's `next` as given, which names no `include_per_item`, does not read the copy
    whole, or when the reader the copy's list leaves out is answered otherwise than for a
    missing document."""
    sent = {"X-Loom-SDK": previous_build("loom-py")}
    async with _mirrored_copy("sdk-per-item-next") as copy:
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:

            async def call(token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
                headers = {"Authorization": f"Bearer {token}", **sent}
                r = await client.post(f"/v1/{op}", json={"org": copy.org, **body}, headers=headers)
                assert r.status_code == 200, r.text[:400]
                return dict(r.json())

            async def tool(token: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                """A context tool's structured answer, as an MCP client of any release
                sends the call."""
                rpc = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Mcp-Session-Id": uuid4().hex,
                    "Accept": "application/json, text/event-stream",
                }
                r = await client.post("/mcp?toolset=context", json=rpc, headers=headers)
                assert r.status_code == 200, r.text[:400]
                result = r.json()["result"]
                assert result.get("isError") is not True, result
                return dict(result["structuredContent"])

            search = {"namespace": copy.namespace, "query": copy.secret, "namespace_scope": "this"}
            found = await call(copy.owner, "knowledge.search", search)
            (hit,) = [h for h in found["results"] if copy.secret in h["content"]]
            replay = hit["next"]
            assert replay["op"] == "knowledge.get", replay
            assert "include_per_item" not in replay["arguments"]
            whole = await call(copy.owner, replay["op"], replay["arguments"])
            assert whole["found"] and whole["complete"] is True, whole
            assert copy.secret in whole["content"]

            refused = await call(copy.outsider, replay["op"], replay["arguments"])
            missing = {**replay["arguments"], "source_uri": f"{hit['source_uri']}-gone"}
            absent = await call(copy.outsider, replay["op"], missing)
            assert not refused["found"] and not absent["found"]
            assert set(refused) == set(absent)
            assert _per_item(refused) == _per_item(absent)

            asked = {"namespace": copy.namespace, "query": copy.secret, "sections": ["knowledge"]}
            searched = await tool(copy.owner, "loom_search", asked)
            hits = searched["knowledge"]["results"]
            (hit,) = [h for h in hits if copy.secret in h.get("content", "")]
            replay = hit["next"]
            assert replay["tool"] == "loom_fetch", replay
            assert "include_per_item" not in replay["arguments"]
            whole = await tool(copy.owner, replay["tool"], replay["arguments"])
            assert whole["found"] and whole["complete"] is True, whole
            assert copy.secret in whole["content"]
