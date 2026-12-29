"""Reads the SDK makes on its own, over HTTP against a server that requires sign-in.
`Agent.automatic_read` sends the client's `automatic_per_item` with the automatic read
mark: at `"own"`, the default, and at `False` a knowledge search serves no mirrored copy
and counts the one the reader's list admits, which a knowledge reader warns of once; at
`True` it serves the copy to that reader alone. A previous release's SDK, which sends
neither, is still served the copy, and a search hit's `next` it replays as given reads the
copy whole. So does an MCP client's read of a hit, by the hit's `next` or, where the hit
names none, by its address. The reader the copy's list leaves out is answered as for a
missing document. LangChain's knowledge retriever, which needs the `langchain` extra,
reads the same way when an application or a model's tool calls it.

A search that served the copy is a read of it: the reader's personal agent token then
writes into the namespace, which a reader the copy's list leaves out reads too, and the
write is kept in the reader's own scope. After a search that served no copy the write is
stored for every reader of the namespace.

A framework's memory recall, in this process (`per_item_writes`), on the token of a
person's agent: at `"own"` it serves the memory rows drawn from a copy that the agent
wrote, and none another writer drew from it, without marking the answer as one that read
a mirror; at `False` none; at `True` every one the reader's check admits, marked, and
under collection limits at `off` the agent's own alone, while the application's own
search takes no limit. A previous release's search serves the agent's own row alone,
and the write it sends next is kept for the agent's person, as that row is.
`loom history list` lists the rows its sign-in wrote and counts the rest it may read,
naming `--include-per-item`, which lists them. LangChain's memory retriever, which needs
its extra, reads the same way. So do the recalls of a client outside the test's event loop,
at each setting and under the limits, which reach this process's server on a loopback
port: CrewAI's, through a `SyncAgent` that runs its own loop on its own thread; AutoGen's,
in an interpreter whose path holds its extra and the standard library alone; and the
TypeScript ones (`sdk/typescript/test/integ/memory-recall-per-item.test.ts`), in node."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import warnings
from asyncio.subprocess import PIPE, STDOUT
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration._in_process import on_port
from tests.integration._per_item_entry import per_item_entry
from tests.integration._resources import unique_org
from tests.integration.fixtures.access import expected_per_item, previous_build
from tests.integration.per_item_world import ROWS as STORED
from tests.integration.per_item_world import PerItemWorld
from tests.integration.per_item_writes import AGENT as WRITER_AGENT
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    R1,
    Writes,
    per_item,
    served,
    writes,
)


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
    from loom import Agent, LoomPerItemWarning
    from loom import per_item as sdk_per_item

    monkeypatch.setattr(sdk_per_item, "_WARNED", set())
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
            return [hit["content"] for hit in answer["results"]], per_item_entry(answer)

        # The default sends "own": no copy, and the one the owner may read counted.
        found, entry = await search(copy.owner)
        assert copy.secret not in found
        assert entry == expected_per_item("own", "none", "own", 1)
        # The outsider's answer reads the same, with nothing the outsider may read left out.
        found, entry = await search(copy.outsider)
        assert copy.secret not in found
        assert entry == expected_per_item("own", "none", "own", 0)
        # A reader warns of the owner's answer, once a process, and never of the outsider's.
        owners, outsiders = answers
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for answer in (outsiders, owners, owners):
                sdk_per_item.warn_left_out(_Reader(), answer)
        said = [str(w.message) for w in caught if issubclass(w.category, LoomPerItemWarning)]
        assert len(said) == 1 and said[0].startswith("_Reader left out 1 document you may read")
        assert "automatic_per_item=True" in said[0]

        found, entry = await search(copy.owner, automatic_per_item=False)
        assert copy.secret not in found
        assert entry == expected_per_item(False, "none", "none", 1)

        # Asked, the read serves the copy under its list, within the recall limit, which
        # admits it here: nothing is left out, and the outsider is still served none.
        found, entry = await search(copy.owner, automatic_per_item=True)
        assert copy.secret in found
        assert entry == expected_per_item(True, "admitted", "admitted", 0)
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
    return [hit["content"] for hit in answer["results"]], per_item_entry(answer)


async def test_a_previous_release_s_search_is_still_served_the_copy() -> None:
    """A previous release's SDK sends no `include_per_item` and no mark: its knowledge
    search is an earlier client's read, served every copy the caller's list admits."""
    async with _mirrored_copy("sdk-per-item-earlier") as copy:
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:
            found, entry = await _earlier_search(client, copy, copy.owner)
        assert copy.secret in found
        assert entry == expected_per_item(None, "admitted", "own", 0)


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


async def _owner_agent_token(client: httpx.AsyncClient, copy: _Copy) -> str:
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
                token = await _owner_agent_token(client, copy)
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
            token = await _owner_agent_token(client, copy)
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
    from loom import Agent, LoomPerItemWarning
    from loom import per_item as sdk_per_item
    from loom.integrations.langchain import LoomKnowledgeRetriever

    monkeypatch.setattr(sdk_per_item, "_WARNED", set())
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
    """The previous release's SDK over HTTP replays a search hit's `next` as given. Fails
    when that `next` names `include_per_item` or does not read the copy whole, or when the
    reader the copy's list leaves out is answered otherwise than for a missing document.

    An MCP client reads a hit by its `next` as given or, where the hit names none, by its
    address. Fails when a compact profile's hit names no `next`, a standard profile's
    names one, or a `next` names `include_per_item`. Fails too when the read does not
    serve the copy whole, or when the same read sent `include_per_item: false`, which
    serves no per-item content, finds the copy."""
    sent = {"X-Loom-SDK": previous_build("loom-py")}
    async with _mirrored_copy("sdk-per-item-next") as copy:
        async with httpx.AsyncClient(base_url=copy.base, timeout=30) as client:

            async def call(token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
                headers = {"Authorization": f"Bearer {token}", **sent}
                r = await client.post(f"/v1/{op}", json={"org": copy.org, **body}, headers=headers)
                assert r.status_code == 200, r.text[:400]
                return dict(r.json())

            async def tool(
                token: str, name: str, arguments: dict[str, Any], profile: str
            ) -> dict[str, Any]:
                """A context tool's structured answer, as an MCP client of any release
                sends the call, on a connection of the schema profile `profile`."""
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
                url = f"/mcp?toolset=context&schema_profile={profile}"
                r = await client.post(url, json=rpc, headers=headers)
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
            assert per_item_entry(refused) == per_item_entry(absent)

            # A standard profile's `loom_search` text says a document hit without `next` is
            # read whole by its address, and its hit leaves out a `next` that is that read;
            # a compact profile's text does not say so, and its hit keeps the `next`.
            asked = {"namespace": copy.namespace, "query": copy.secret, "sections": ["knowledge"]}
            for profile in ("standard", "compact"):
                searched = await tool(copy.owner, "loom_search", asked, profile)
                hits = searched["knowledge"]["results"]
                (hit,) = [h for h in hits if copy.secret in h.get("content", "")]
                assert ("next" in hit) is (profile == "compact"), hit
                if "next" in hit:
                    assert hit["next"]["tool"] == "loom_fetch", hit
                    read = hit["next"]["arguments"]
                    assert "include_per_item" not in read, hit
                else:
                    read = {"source_uri": hit["source_uri"], "namespace": hit["namespace"]}
                whole = await tool(copy.owner, "loom_fetch", read, profile)
                assert whole["found"] and whole["complete"] is True, whole
                assert copy.secret in whole["content"]
                # The copy is served for the setting the read leaves out, which the tool
                # reads: sent `false`, the same read finds no document.
                at_false = {**read, "include_per_item": False}
                closed = await tool(copy.owner, "loom_fetch", at_false, profile)
                assert closed["found"] is False, (profile, closed)
                assert copy.secret not in json.dumps(closed), profile


# --- Memory recalls and the history list, in this process over HTTP (`per_item_writes`),
# where a read records its items (`recorded`).
#
# `P`'s list names x and l. Bot w's rows of `eng~derived` carry `P` (`pricing` among them:
# A, labelled for `P`'s readers by another writer), and so does the decision w's run drew
# from `P`. x's personal agent read `P`, then wrote B, which Loom kept for x. Each recall
# below runs on a fresh token of that agent: its writer is the agent's, so B is its own,
# and its writes gather only the reads that token made.

ROW_A = "pricing"
DECISION = "decision"
ROW_B = "kept-b"
# What each of the three rows holds, which a recall for it finds.
TEXTS = {
    ROW_A: STORED[ROW_A],
    DECISION: "Ship the price list with the export screen next quarter.",
    ROW_B: "Next quarter the price list moves to the east archive.",
}
RECALLED = set(TEXTS)


def _agent_token(w: PerItemWorld) -> str:
    """A new token of x's personal agent, which writes as the agent and reads as x."""
    from server.auth.jwt import mint_token

    return mint_token(
        "sa:x-agent",
        w.org,
        [ENG, R1],
        ["writer"],
        ttl_seconds=600,
        creator="x",
        reads_as_creator=True,
    )


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads record their items, as on a fleet that runs this build: this process sends no
    heartbeat, which would say so."""
    from server.memory.app import run_reads

    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)


async def _memory_rows(made: Writes) -> PerItemWorld:
    """The decision bot w's run drew from `P`, and B, which x's agent wrote after it read
    `P`, kept for x."""
    w = made.w
    sent = await made.bot_run("decision-run", w.item_p)
    body = {"namespace": ENG, "agent": WRITER_AGENT, "memory_key": DECISION}
    decided = await w.ok(
        "wr", "memory.set", {**body, "value": TEXTS[DECISION], "memory_type": "decision"}, **sent
    )
    assert decided["withheld"]["kept_in"] is None, decided
    w.tokens["x-agent"] = _agent_token(w)
    fetched = {"namespace": ENG, "source_uri": w.p.public_uri, "include_per_item": True}
    assert (await w.ok("x-agent", "knowledge.get", fetched))["found"]
    body = {"namespace": ENG, "agent": WRITER_AGENT, "memory_key": ROW_B, "value": TEXTS[ROW_B]}
    kept = await w.ok("x-agent", "memory.set", body)
    assert kept["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, kept
    return w


@asynccontextmanager
async def _in_process(w: PerItemWorld, token: str, **options: Any) -> AsyncIterator[Any]:
    """An SDK `Agent` of `eng` on `token`, sending to this process's server."""
    from loom import Agent

    async with Agent(
        org=w.org,
        namespace=ENG,
        agent="recaller",
        base_url="http://test",
        api_key=token,
        auto_run=False,
        **options,
    ) as agent:
        built = agent.transport._client
        agent.transport._client = httpx.AsyncClient(
            transport=w.http._transport,
            base_url="http://test",
            headers=built.headers,
            auth=built.auth,
            event_hooks=built.event_hooks,
            timeout=60.0,
        )
        await built.aclose()
        yield agent


async def _recall(agent: Any) -> tuple[set[str], list[dict[str, Any]]]:
    """The rows of `TEXTS` a framework recall's `memory.search` finds, one automatic read
    for each row's text, and the answers."""
    from loom.memory import recall_body

    found: set[str] = set()
    answers = []
    for text in TEXTS.values():
        answer = await agent.automatic_read("memory.search", recall_body(text, top_k=10))
        answers.append(answer)
        found |= {hit["memory_key"] for hit in answer["results"]}
    return found & RECALLED, answers


async def _searched_unmarked(w: PerItemWorld, token: str) -> set[str]:
    """The rows of `TEXTS` the application's own `memory.search` on `token` serves, one for
    each row's text, asking for per-item content without the automatic read mark, which no
    collection limit binds. It names `include_per_item`, so it is served the same whether
    this tree's SDK is below its `client_build.PER_ITEM_RELEASE` entry, where a search that
    names none reads its writer's own rows alone, or at it."""
    from loom.memory import recall_body
    from loom.per_item import FIELD

    found: set[str] = set()
    async with _in_process(w, token) as agent:
        for text in TEXTS.values():
            answer = await agent.call("memory.search", {**recall_body(text, top_k=10), FIELD: True})
            found |= {hit["memory_key"] for hit in answer["results"]}
    return found & RECALLED


async def _then_writes(w: PerItemWorld, token: str, key: str, **headers: str) -> dict[str, Any]:
    """The answer of the write the recall's caller sends next, on the recall's token, with
    `headers` beside it."""
    body = {"org": w.org, "namespace": ENG, "agent": WRITER_AGENT, "memory_key": key}
    r = await w.http.post(
        "/v1/memory.set",
        json={**body, "value": f"After the task: {key}."},
        headers={"Authorization": f"Bearer {token}", **headers},
    )
    assert r.status_code == 200, r.text[:400]
    return dict(r.json())


@pytest.mark.usefixtures("recorded")
async def test_a_memory_recall_serves_per_item_rows_as_the_client_asks(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an automatic recall at `"own"` serves another writer's row drawn from
    `P` or leaves out the agent's own, or marks the answer as one that read a mirror;
    when one at `False` serves any such row; when one at `True` serves fewer than the
    check admits, or does not mark the answer; when the collection limits at `off` leave
    out the agent's own row or let another's in; or when the application's own search
    under those limits leaves out a row the check admits."""
    w = await _memory_rows(writes)

    # "own", the default: B alone, unmarked; x's agent's next write draws on B's `P`.
    token = _agent_token(w)
    async with _in_process(w, token) as agent:
        found, answers = await _recall(agent)
    assert found == {ROW_B}
    assert not any(answer.get("mirrored") for answer in answers)
    after = await _then_writes(w, token, "after-own")
    assert after["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, after
    # A read of B by key serves it too, and none of A.
    for key, user, serves in ((ROW_B, "x", True), (ROW_A, "-", False)):
        body = {"namespace": ENG, "agent": WRITER_AGENT, "user_id": user, "memory_key": key}
        got = await w.ok(
            "x-agent",
            "memory.get",
            {**body, "include_per_item": "own"},
            **{"X-Loom-Read": "automatic"},
        )
        assert got["found"] is serves, (key, got)

    # False: none of them, and the next write is stored in `eng` itself.
    token = _agent_token(w)
    async with _in_process(w, token, automatic_per_item=False) as agent:
        found, answers = await _recall(agent)
    assert found == set()
    assert not any(answer.get("mirrored") for answer in answers)
    after = await _then_writes(w, token, "after-none")
    assert after["withheld"] is None, after
    assert [h["namespace"] for h in await writes.heads("after-none")] == [ENG]

    # True: every row the check admits, and the answer is marked.
    token = _agent_token(w)
    async with _in_process(w, token, automatic_per_item=True) as agent:
        found, answers = await _recall(agent)
    assert found == RECALLED
    assert any(answer.get("mirrored") for answer in answers)
    after = await _then_writes(w, token, "after-all")
    assert after["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, after

    # With `eng`'s limits at `off`, an automatic recall serves the agent's own row alone;
    # its listing names the limit. The application's own search takes no limit.
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_bulk_per_item_default", "off")
    monkeypatch.setattr(settings, "knowledge_recall_per_item_default", "off")
    token = _agent_token(w)
    async with _in_process(w, token, automatic_per_item=True) as agent:
        found, _ = await _recall(agent)
        assert found == {ROW_B}
        listed = await agent.automatic_read("memory.list", {"user_id": "*", "agent": "*"})
        entry = per_item_entry(listed)
        assert entry is not None and entry["reason"] == "clamped", listed
    assert await _searched_unmarked(w, token) == RECALLED


@pytest.mark.usefixtures("recorded")
async def test_a_previous_release_s_memory_search_serves_its_own_row(
    writes: Writes,  # noqa: F811
) -> None:
    """A previous release's SDK sends no `include_per_item` and no mark: its memory search
    is an earlier client's read, served the rows its writer wrote and none another writer
    drew from `P`, and the write it sends next draws on what it read. Fails when it serves
    A or the decision, leaves out B, or the next write is not kept for x as B is."""
    w = await _memory_rows(writes)
    token = _agent_token(w)
    build = {"X-Loom-SDK": previous_build("loom-py")}
    found: set[str] = set()
    for text in TEXTS.values():
        r = await w.http.post(
            "/v1/memory.search",
            json={"org": w.org, "namespace": ENG, "agent": "*", "query": text, "top_k": 10},
            headers={"Authorization": f"Bearer {token}", **build},
        )
        assert r.status_code == 200, r.text[:400]
        found |= {hit["memory_key"] for hit in r.json()["results"]}
    assert found & RECALLED == {ROW_B}
    after = await _then_writes(w, token, "after-previous", **build)
    assert after["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, after


@pytest.mark.usefixtures("recorded")
async def test_the_history_list_lists_its_own_per_item_rows_and_counts_the_rest(
    writes: Writes,  # noqa: F811
) -> None:
    """`loom history list` from x's CLI sign-in, which wrote neither A nor B: without
    `--include-per-item` it sends no `include_per_item`, lists the row x wrote that carries
    `P`, and prints the count of the rest with the flag's name; with it, A and B are
    listed. Fails when the list leaves out x's own row, serves A or B unasked, or counts
    none of them."""
    from loom import cli, cli_history
    from loom import per_item as sdk_per_item

    w = await _memory_rows(writes)
    await writes.read(w.item_p)
    await writes.ok("login-note", "The price list is final.", per_item_outcome="labelled")
    known = datetime.now(UTC).isoformat()

    async def listed(*flags: str) -> tuple[dict[str, Any], dict[str, Any]]:
        argv = ["history", "list", "--namespace", ENG, "--org", w.org, "--user-id", "*"]
        args = cli.build_parser().parse_args([*argv, "--known-as-of", known, *flags])
        body = cli_history.list_request(args, None)
        return body, await w.ok("xw", "memory.list", {"namespace": ENG, **body})

    body, answer = await listed()
    assert sdk_per_item.FIELD not in body
    keys = {e["memory_key"] for e in answer["entries"]}
    assert "login-note" in keys and not keys & {ROW_A, ROW_B}, keys
    lines = cli_history.left_out_lines(sdk_per_item.left_out(answer), set())
    assert sdk_per_item.left_out(answer) >= 2 and "--include-per-item" in lines[0], answer

    body, answer = await listed("--include-per-item")
    assert body[sdk_per_item.FIELD] is True
    assert {ROW_A, ROW_B} <= {e["memory_key"] for e in answer["entries"]}


def _missing(module: str) -> bool:
    """Whether `module`, an SDK extra's framework, is not installed here."""
    return importlib.util.find_spec(module) is None


@pytest.mark.skipif(_missing("langchain_core"), reason="needs the langchain extra")
@pytest.mark.usefixtures("recorded")
async def test_a_memory_retriever_reads_as_the_client_asks(
    writes: Writes,  # noqa: F811
) -> None:
    """LangChain's memory retriever sends the client's setting: at `"own"` it serves B
    alone, at `True` A and the decision too."""
    from loom.integrations.langchain import LoomMemoryRetriever

    w = await _memory_rows(writes)
    for setting, expected in (("own", {ROW_B}), (True, RECALLED)):
        async with _in_process(w, _agent_token(w), automatic_per_item=setting) as agent:
            retriever = LoomMemoryRetriever(agent=agent, k=10, honour_abstain=False)
            docs = [d for text in TEXTS.values() for d in await retriever.ainvoke(text)]
        assert {str(d.metadata.get("memory_key")) for d in docs} & RECALLED == expected, setting


# --- The recalls of a client outside the test's event loop, which reach this process's server
# on a loopback port, each setting on a new token of x's agent: CrewAI's, whose `SyncAgent`
# runs a loop of its own on its own thread, and AutoGen's and the TypeScript ones, in another
# process. Each reads as the core case: at `"own"` B alone, no answer marked, and the next
# write kept for x; at `False` none, and the next write stored in `eng`; at `True` all three,
# an answer marked, and the next write kept for x; under `eng`'s limits at `off`, B alone,
# while the application's own search serves all three.

# The client's setting, and whether `eng`'s collection limits are at `off`.
PHASES: tuple[tuple[bool | str, bool], ...] = (
    ("own", False),
    (False, False),
    (True, False),
    (True, True),
)
# The memory type and user each row is stored under, which a recall that names one reaches.
STORED_AS = {ROW_A: ("semantic", "-"), DECISION: ("decision", "-"), ROW_B: ("semantic", "x")}
# The TypeScript SDK, whose recall cases need its packages installed.
TS_SDK = Path(__file__).resolve().parents[2] / "sdk" / "typescript"


def _served_at(setting: bool | str, clamped: bool) -> set[str]:
    """The rows of `TEXTS` an automatic recall at `setting` serves: the agent's own B at
    `"own"` and under the limits, every one the check admits at `True`, none at `False`."""
    if clamped or setting == "own":
        return {ROW_B}
    return RECALLED if setting is True else set()


@dataclass(frozen=True)
class _Sent:
    """One request a recall's client sent: its op, its read mark, the `include_per_item` it
    sent ("-" for none), and whether its answer is marked `mirrored` and which fields it
    names in `ignored_args`."""

    op: str
    read: str | None
    per_item: Any
    mirrored: bool
    ignored: Sequence[str]


def _recording(sent: list[_Sent]) -> Callable[[httpx.Response], Awaitable[None]]:
    """A response hook for an SDK client's `httpx` client that records in `sent` each request
    the client sent."""
    from loom.per_item import FIELD, READ_HEADER

    async def heard(response: httpx.Response) -> None:
        await response.aread()
        request, answer = response.request, response.json()
        sent.append(
            _Sent(
                op=request.url.path.removeprefix("/v1/"),
                read=request.headers.get(READ_HEADER),
                per_item=json.loads(request.content).get(FIELD, "-"),
                mirrored=answer.get("mirrored") is True,
                ignored=answer.get("ignored_args") or (),
            )
        )

    return heard


def _check_recall(
    found: set[str], sent: Sequence[_Sent], setting: bool | str, clamped: bool
) -> None:
    """Fails when a recall at `setting` serves other rows of `TEXTS` than `_served_at`; when
    one of its searches lacks the read mark or the setting, or the server ignores the
    setting; or, outside the limits, when an answer is marked at `"own"` or `False`, or none
    is at `True`."""
    from loom.per_item import AUTOMATIC, FIELD

    assert found == _served_at(setting, clamped), (setting, clamped, found)
    searches = [s for s in sent if s.op == "memory.search"]
    assert len(searches) >= len(TEXTS), sent
    for s in searches:
        assert (s.read, s.per_item) == (AUTOMATIC, setting), s
        assert FIELD not in s.ignored, s
    if not clamped:
        assert any(s.mirrored for s in searches) is (setting is True), searches


async def _then_kept_or_stored(made: Writes, token: str, setting: bool | str, key: str) -> None:
    """Fails when the write `token` sends next, after a recall at `setting`, is not kept for
    x where the recall served a row drawn from `P` (`"own"`, `True`), or not stored in `eng`
    itself where it served none (`False`)."""
    after = await _then_writes(made.w, token, key)
    if setting is False:
        assert after["withheld"] is None, after
        assert [h["namespace"] for h in await made.heads(key)] == [ENG]
    else:
        assert after["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, after


async def _each_phase(
    made: Writes,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    recall: Callable[[str, bool | str, bool], Awaitable[None]],
) -> None:
    """`recall(token, setting, clamped)`, which runs a client's recall and checks what it
    served, at each of `PHASES` on a new token of x's agent. Fails when the write that token
    sends next is not where `_then_kept_or_stored` says, or when the application's own
    search under the limits leaves out a row the check admits."""
    from server.settings import settings

    for n, (setting, clamped) in enumerate(PHASES):
        token = _agent_token(made.w)
        with monkeypatch.context() as patch:
            if clamped:
                # `eng` sets no limit of its own, so the deployment defaults bind it.
                patch.setattr(settings, "knowledge_bulk_per_item_default", "off")
                patch.setattr(settings, "knowledge_recall_per_item_default", "off")
            await recall(token, setting, clamped)
            if clamped:
                assert await _searched_unmarked(made.w, token) == RECALLED
        if not clamped:
            await _then_kept_or_stored(made, token, setting, f"after-{label}-{n}")


def _crew_recall(
    url: str, org: str, token: str, setting: bool | str, families: Path | None
) -> tuple[set[str], list[_Sent]]:
    """CrewAI's recall over a `SyncAgent` of `eng` at `url` on `token` at `setting`, one
    recall of a new memory for each row's text: the rows of `TEXTS` it served and the
    requests it sent. Inside automatic work when `families` names a directory, each recall
    a new conversation's family there, since a family an answer marked stops its later
    automatic reads. It blocks, so the test runs it off its loop, which serves the requests."""
    from loom import SyncAgent
    from loom.integrations.crewai import LoomCrewMemory
    from loom.session_protection import SessionProtection

    found: set[str] = set()
    sent: list[_Sent] = []
    with SyncAgent(
        org,
        ENG,
        "recaller",
        base_url=url,
        api_key=token,
        auto_run=False,
        automatic_per_item=setting,
    ) as agent:
        agent.transport._client.event_hooks["response"].append(_recording(sent))
        for text in TEXTS.values():
            memory = LoomCrewMemory(agent=agent, honour_abstain=False)
            family = SessionProtection.create(base=families) if families else None
            with family.automatic() if family else nullcontext():
                found |= {match.record.id for match in memory.recall(text, limit=10)}
    return found & RECALLED, sent


@pytest.mark.skipif(_missing("crewai"), reason="needs the crewai extra")
@pytest.mark.usefixtures("recorded")
async def test_a_crew_s_memory_recall_reads_as_the_client_asks(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CrewAI's recall over a `SyncAgent`, outside automatic work and inside it, at each
    setting. Fails as `_check_recall` and `_each_phase` say."""
    w = await _memory_rows(writes)
    async with on_port(w.http._transport.app) as url:

        async def recall(token: str, setting: bool | str, clamped: bool) -> None:
            for families in (None, tmp_path / "families"):
                found, sent = await asyncio.to_thread(
                    _crew_recall, url, w.org, token, setting, families
                )
                _check_recall(found, sent, setting, clamped)

        await _each_phase(writes, monkeypatch, "crew", recall)


async def _autogen_recall(
    target: str, url: str, org: str, token: str, setting: bool | str, families: Path
) -> tuple[set[str], list[_Sent]]:
    """`_autogen_recall.py` run against `url` on `token` at `setting` by this interpreter
    with `-S -P`, whose path then holds `target` and the standard library alone: the rows of
    `TEXTS` it served and the requests it sent. Each text is read by a client of its own,
    which binds a new session protection family under `families` and declares it, since a
    family an answer marked stops its later automatic reads."""
    asked = {"base_url": url, "org": org, "namespace": ENG, "token": token, "setting": setting}
    request = json.dumps({**asked, "families": str(families), "texts": [*TEXTS.values()]})
    script = Path(__file__).with_name("_autogen_recall.py")
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-S",
        "-P",
        str(script),
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        env={**os.environ, "PYTHONPATH": target},
    )
    out, err = await child.communicate(request.encode())
    assert child.returncode == 0, err.decode()[-4000:]
    answer = json.loads(out)
    return set(answer["found"]) & RECALLED, [_Sent(**s) for s in answer["sent"]]


@pytest.mark.usefixtures("recorded")
async def test_autogen_s_memory_recall_reads_as_the_client_asks(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """AutoGen's `update_context` at each setting, in an interpreter whose path holds the
    private target `LOOM_AUTOGEN_CLIENT` names, with the SDK's `autogen` extra, and the
    standard library alone: the server's environment needs a later `protobuf` than
    `autogen-core` allows. Each text is read by a client that declares session protection
    over a family of its own. Fails as `_check_recall` and `_each_phase` say."""
    target = os.environ.get("LOOM_AUTOGEN_CLIENT") or pytest.skip(
        "LOOM_AUTOGEN_CLIENT names no target holding the autogen extra"
    )
    w = await _memory_rows(writes)
    async with on_port(w.http._transport.app) as url:

        async def recall(token: str, setting: bool | str, clamped: bool) -> None:
            families = tmp_path / "families"
            found, sent = await _autogen_recall(target, url, w.org, token, setting, families)
            _check_recall(found, sent, setting, clamped)

        await _each_phase(writes, monkeypatch, "autogen", recall)


def _vitest_report(report: Path) -> dict[str, Any]:
    """The JSON report vitest wrote to `report`; empty when it wrote none."""
    return json.loads(report.read_text()) if report.exists() else {}


async def _vitest(report: Path, env: dict[str, str]) -> None:
    """Run the TypeScript SDK's memory recall cases under `env`, reporting to `report`.
    Fails when a case fails or skips."""
    child = await asyncio.create_subprocess_exec(
        "npm",
        "--prefix",
        str(TS_SDK),
        "run",
        "test:integ",
        "--",
        "test/integ/memory-recall-per-item.test.ts",
        "--reporter=json",
        f"--outputFile={report}",
        env={**os.environ, **env},
        stdout=PIPE,
        stderr=STDOUT,
    )
    out, _ = await child.communicate()
    result = await asyncio.to_thread(_vitest_report, report)
    failed = [
        message
        for file in result.get("testResults", [])
        for case in file["assertionResults"]
        for message in case["failureMessages"]
    ]
    assert child.returncode == 0 and result.get("success"), failed or out.decode()[-4000:]
    left = [result[k] for k in ("numFailedTests", "numPendingTests", "numTodoTests")]
    assert left == [0, 0, 0] and result["numPassedTests"] > 0, result


@pytest.mark.skipif(
    shutil.which("npm") is None or not (TS_SDK / "node_modules").is_dir(),
    reason="needs node and the TypeScript SDK's packages (npm --prefix sdk/typescript ci)",
)
@pytest.mark.usefixtures("recorded")
async def test_the_typescript_memory_recalls_read_as_the_client_asks(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The TypeScript recalls (`sdk/typescript/test/integ/memory-recall-per-item.test.ts`),
    run by vitest in node once per setting, with the setting, the rows and the keys the
    setting serves in `LOOM_RECALL`. Fails when a case of that file fails or skips, or as
    `_each_phase` says."""
    rows = [
        {"key": key, "text": TEXTS[key], "memory_type": kind, "user_id": user, "own": key == ROW_B}
        for key, (kind, user) in STORED_AS.items()
    ]
    w = await _memory_rows(writes)
    async with on_port(w.http._transport.app) as url:

        async def recall(token: str, setting: bool | str, clamped: bool) -> None:
            served = sorted(_served_at(setting, clamped))
            world = {"setting": setting, "clamped": clamped, "served": served, "user": "x"}
            env = {"LOOM_BASE_URL": url, "LOOM_API_KEY": token, "LOOM_ORG": w.org}
            env |= {"LOOM_NAMESPACE": ENG, "LOOM_RECALL": json.dumps({**world, "rows": rows})}
            await _vitest(tmp_path / f"recall-{setting}-{clamped}.json", env)

        await _each_phase(writes, monkeypatch, "typescript", recall)
