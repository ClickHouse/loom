"""The posture world's directory restricts what it is given in ORG alone, and an
unreadable one raises; its wire keeps what reached it, with `secret` restricted; its hits
name the namespace storing them; its memory.ask and native answer post their model's
prompt to LLM_URL."""

from __future__ import annotations

import json

import httpx
import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.errors import ModelEndpointInsecure
from server.llm import customer
from tests.unit.posture_world import (
    LLM_URL,
    MIRROR,
    ORG,
    ROOT,
    RestrictedDirectory,
    WireLLM,
    knowledge_hit,
    memory_hit,
    wire_client,
)
from tests.unit.posture_world import ask as ask  # the fixture
from tests.unit.posture_world import assistant as assistant  # the fixture
from tests.unit.posture_world import sent as sent  # the fixture


async def test_the_directory_restricts_what_it_is_given_in_org_alone() -> None:
    d = RestrictedDirectory(frozenset({"secret"}))
    assert await d.is_restricted(ORG, "secret")
    assert not await d.is_restricted(ORG, "open")
    assert not await d.is_restricted("beta", "secret")
    assert await d.restricted_set(ORG) == {"secret"}
    assert await d.restricted_set("beta") == frozenset()
    broken = RestrictedDirectory(frozenset({"secret"}), broken=True)
    with pytest.raises(ClassificationUnavailable):
        await broken.is_restricted(ORG, "open")
    with pytest.raises(ClassificationUnavailable):
        await broken.restricted_set(ORG)


async def test_the_wire_keeps_what_reached_it_and_secret_is_restricted(
    sent: list[httpx.Request],
) -> None:
    with customer.for_org(ORG, namespace="open"):
        async with wire_client(sent) as client:
            response = await client.post(ROOT + "/embeddings", json={"input": ["text"]})
        answer = await WireLLM(sent, "Yes.").complete("system", "user")
    assert response.status_code == 200 and response.json() == {}
    assert [str(r.url) for r in sent] == [ROOT + "/embeddings", LLM_URL]
    assert json.loads(sent[1].content) == {"system": "system", "user": "user"}
    assert (answer.text, answer.model) == ("Yes.", "m")
    with customer.for_org(ORG, namespace="secret"), pytest.raises(ModelEndpointInsecure):
        await WireLLM(sent).complete("system", "user")
    assert len(sent) == 2


def test_a_hit_names_the_namespace_storing_it() -> None:
    assert knowledge_hit("open").namespace == "open"
    assert knowledge_hit("open", stored_in=MIRROR)._stored_at == (MIRROR, "doc://open")
    row = memory_hit("k0", "secret", distance=0.25)
    assert (row.memory_key, row.namespace, row.similarity) == ("k0", "secret", 0.75)


async def test_the_ask_posts_its_model_s_prompt_to_the_wire(ask, sent) -> None:
    ask.found = [memory_hit("k0"), memory_hit("k1")]
    await ask.run()
    assert sent and {str(r.url) for r in sent} == {LLM_URL}


async def test_the_native_answer_posts_its_model_s_prompt_to_the_wire(assistant, sent) -> None:
    await assistant("our deployment policy")
    assert [str(r.url) for r in sent] == [LLM_URL]
