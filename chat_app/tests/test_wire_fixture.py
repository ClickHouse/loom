"""The wire shapes in `fixtures/wire.json` are what the app sends and what the fake Loom
answers: the `identity.members_in` request and its answer, the `knowledge.catalog`
request of a catalogue view and the most namespaces past the home one it names, the
`loom` object of a question read under a group with more namespaces, and the audience
and namespaces the answer echoes. Loom's `tests/unit/test_chat_app_wire_fixture.py`
holds the same file to the server's wire models, so neither the app nor the fake Loom
drifts from the server unnoticed."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from core.turns import QUESTION, both_passes, put
from fake_loom import FakeLoom
from loom_chat_app import audience, catalog
from loom_chat_app.adapters.base import ConversationInfo
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.catalog import Reader
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import Asker, LoomClient
from loom_chat_app.store.base import Store

WIRE = json.loads((Path(__file__).parent / "fixtures" / "wire.json").read_text(encoding="utf-8"))


async def test_the_members_in_call_and_its_answer_are_the_fixture_s(
    fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    shape = WIRE["members_in"]
    request = shape["request"]
    fake_loom.members[request["group"]] = set(request["persons"])
    group, persons = request["group"], request["persons"]
    assert await loom_client.members_in(group, persons, request_id="chat-1")
    assert fake_loom.members_asked == [request]
    assert audience.MEMBERS_IN_CHUNK == shape["chunk"]
    async with httpx.AsyncClient() as http:
        answered = await http.post(f"{fake_loom.url}/v1/identity.members_in", json=request)
    assert answered.json() == shape["reply"]


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_a_catalogue_read_is_the_fixture_s(
    fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    shape = WIRE["catalog"]
    request = shape["request"]
    runner = make_runner(loom={"namespaces": request["namespaces"]})
    reader = Reader("workspace-1", "member-1", Asker("person", "member-1@example.com"))
    assert await runner.catalog.view(reader, request_id="chat-1") is not None
    assert [body for body, _ in fake_loom.catalog_asked] == [request]
    assert catalog.CATALOG_NAMESPACES_MAX == shape["chunk"]


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_a_question_read_under_a_group_sends_and_echoes_the_fixture_s_shapes(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    ask, echo = WIRE["ask"], WIRE["echo"]
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    platform.members_of["channel-1"] = ["member-1"]
    fake_loom.members[ask["audience"]] = {"member-1@example.com"}
    runner = make_runner(
        identity={"owner_contact": "owner-1"},
        audience={"map": {"channel-1": ask["audience"]}},
        loom={"namespaces": ask["namespaces"]},
    )
    await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    await both_passes(store, runner)
    [sent] = fake_loom.options
    assert {name: sent.get(name) for name in ask} == ask
    body = {"messages": [{"role": "user", "content": QUESTION}], "loom": ask}
    async with httpx.AsyncClient() as http:
        streamed = await http.post(f"{fake_loom.url}/v1/assistant/chat/completions", json=body)
    events = [json.loads(line[6:]) for line in streamed.text.splitlines() if line[6:7] == "{"]
    [citations] = [e for e in events if e.get("object") == "loom.citations"]
    assert {name: citations.get(name) for name in echo} == echo
