"""What an answer serves of per-item content when no call names `include_per_item`: the
dashboard assistant's (`assistant.ask`), `memory.ask`'s and `knowledge.synthesize`'s,
each a deliberate read.

In this process over HTTP and MCP (`per_item_writes`): two runs of bot w, each of which
read the copy `P`, whose list names x and l, write the two versions of the decision
`quote-owner` in `eng`, each labelled with `P`'s item set; r reads `eng` and `P`'s list
leaves r out. The model is scripted: the assistant's through the scripted-answer harness
(`_scripted_answer_asgi`), which reads each tool call at the answer's own gate, and the
other two answers' at each synthesis stage of the fake provider, whose prompts the cases
read. x's assistant answer cites `P` and both versions verified. x's `memory.ask` cites
the decision's current version, the one it reads, beside `P`'s passage, and x's
`knowledge.synthesize` of `P` cites `P`, the one document it reads. r's answers cite
neither and count nothing. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from tests.integration import _scripted_answer_asgi as scripted
from tests.integration._per_item_entry import per_item_entry, withheld_count
from tests.integration.per_item_world import AGENT, ENG, PerItemWorld, per_item  # noqa: F401
from tests.integration.per_item_writes import Writes, writes  # noqa: F401 — fixture reuse
from tests.integration.test_write_label_rules import label_server

pytestmark = pytest.mark.asyncio

# The decision's key and the text of each version, oldest first.
OWNER = "quote-owner"
VERSIONS = (
    "The pricing team owns the price list.",
    "The sales team owns the price list from next quarter.",
)
# A line of `P`'s text, and what each answer is asked.
PRICE = "The price list."
QUESTION = "Who owns the price list?"
# A chunk citation of a synthesis prompt: `[source#idx]`.
CHUNK = re.compile(r"\[([^\s\[\],;]+#\d+)\]")


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """`label_server` with the assistant's chat route on (`scripted.answering`)."""
    async with label_server(monkeypatch, attach=scripted.answering(monkeypatch)) as pair:
        yield pair


async def _decided(writes: Writes) -> list[str]:  # noqa: F811
    """Bot w's two versions of `OWNER`, each written by a run that read `P`; the version
    of each, oldest first, as x's `memory.history` lists them."""
    w = writes.w
    for text in VERSIONS:
        sent = await writes.bot_run(f"bot-owner-{uuid4().hex[:6]}", w.item_p)
        body = {
            "namespace": ENG,
            "agent": AGENT,
            "memory_key": OWNER,
            "value": text,
            "tags": ["decision"],
            "wait_for_verdict": True,
        }
        held = (await w.ok("wr", "memory.set", body, **sent))["withheld"]
        assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held
    body = {"namespace": ENG, "agent": AGENT, "memory_key": OWNER}
    rows = list(reversed((await w.ok("x", "memory.history", body))["rows"]))
    assert [row["value"] for row in rows] == list(VERSIONS), rows
    return [str(row["version_text"]) for row in rows]


async def test_the_assistant_cites_a_copy_and_each_version_of_a_decision_drawn_from_it(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asked on the chat route, which sends no `include_per_item`, who owns the price list
    and how that changed, an answer searches for `P` and reads the decision's history.
    Fails when x's answer does not cite `P` and both versions verified, or when r's answer
    is sent a hit of `P`, a version's text or a count of what it left out, or cites
    anything."""
    w = writes.w
    versions = await _decided(writes)
    reads = scripted.Turn(
        calls=[
            ("loom_search", {"query": "price list"}),
            ("loom_memory_history", {"memory_key": OWNER, "agent": AGENT}),
        ]
    )
    told = (
        f"The price list is the copy [doc:{w.p.public_uri}]. The pricing team owned it"
        f" [memory:{OWNER}@v{versions[0]}]; the sales team owns it from next quarter"
        f" [memory:{OWNER}@v{versions[1]}]."
    )

    async def answer(who: str, text: str) -> scripted.ScriptedAnswer:
        return await scripted.run_case(
            w.http,
            monkeypatch,
            w.tokens[who],
            ENG,
            [reads, text],
            question=f"{QUESTION} How did that change?",
            namespaces=[],
        )

    read = await answer("x", told)
    cited = read.checked["citations"]
    assert sorted((c["kind"], c["verified"]) for c in cited) == [
        ("doc", True),
        ("memory", True),
        ("memory", True),
    ], cited

    unread = await answer("r", "Nothing this namespace holds says who owns the price list.")
    results = [*unread.results("loom_search"), *unread.results("loom_memory_history")]
    shown = json.dumps(results)
    for text in (w.p.public_uri, PRICE, *VERSIONS):
        assert text not in shown, text
    assert withheld_count(results) == 0, results
    assert unread.checked["citations"] == []


def _scripted_synthesis(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The fake provider's answer at each synthesis stage, and the (stage, prompt) of every
    call it is sent, in order: `memory.ask`'s answer cites `OWNER`, and each
    `knowledge.synthesize` pass cites the first chunk its prompt shows."""
    from server.llm.client import LLMResult, get_llm_client_for_model
    from server.llm.fake import FakeLLMClient
    from server.observability.genai import current_stage
    from server.settings import settings

    assert get_llm_client_for_model(settings.memory_ask_synth_model.strip()).provider == "fake"
    original = FakeLLMClient.complete
    sent: list[tuple[str, str]] = []

    async def complete(
        client: FakeLLMClient, system: str, user: str, *args: Any, **kwargs: Any
    ) -> LLMResult:
        result = await original(client, system, user, *args, **kwargs)
        stage = str(current_stage())
        sent.append((stage, user))
        if stage.startswith("ask_synthesize"):
            return replace(result, text=f"{VERSIONS[-1]} [{OWNER}]")
        if stage.startswith("knowledge_synthesize_"):
            chunks = CHUNK.findall(user)
            return replace(result, text=f"{PRICE} [{chunks[0]}]" if chunks else "")
        return result

    monkeypatch.setattr(FakeLLMClient, "complete", complete)
    return sent


async def _answered(
    w: PerItemWorld, who: str, op: str, body: dict[str, Any], *, mcp: bool
) -> dict[str, Any]:
    """`who`'s `op` of `eng` with `body` over HTTP, or with `mcp` as a `loom_op` tool call,
    which must succeed: its answer, or the tool's structured one."""
    sent = {"namespace": ENG, **body}
    if not mcp:
        return dict(await w.ok(who, op, sent))
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": w.org, **sent}}},
    }
    headers = {
        "Authorization": f"Bearer {w.tokens[who]}",
        "Mcp-Session-Id": uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await w.http.post("/mcp", json=rpc, headers=headers)
    assert r.status_code == 200, r.text[:400]
    result = r.json()["result"]
    assert result.get("isError") is not True, result
    return dict(result["structuredContent"])


# `memory.ask` with every answer path but the synthesis off, as `_mirror_ask_case` asks.
ASKED = {
    "agent": AGENT,
    "query": QUESTION,
    "namespace_scope": "this",
    "search_mode": "hybrid",
    "reinforce": False,
    "depth": "excerpt",
    "precedents": False,
    "llm_cache": False,
    "decompose": "off",
    "personalization": "none",
    "personalize": False,
    "world_knowledge": "forbid",
}


@pytest.mark.parametrize("mcp", [False, True], ids=["http", "mcp"])
async def test_an_asked_answer_cites_a_copy_and_a_decision_drawn_from_it_for_its_readers(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mcp: bool,
) -> None:
    """`memory.ask` of `eng` and `knowledge.synthesize` of `P`, neither sending
    `include_per_item`, over HTTP or as MCP tool calls. Fails when x's `memory.ask` does
    not cite the decision or its model is not shown `P`'s passage, or when x's
    `knowledge.synthesize` does not read `P` and cite it; or when r's model is shown `P`'s
    text or a version's, r's answers cite the decision or `P`, or either answer counts
    what it left out."""
    w = writes.w
    await _decided(writes)
    sent = _scripted_synthesis(monkeypatch)
    synthesize = {"source_uris": [w.p.public_uri], "task": QUESTION}

    asked = await _answered(w, "x", "memory.ask", ASKED, mcp=mcp)
    assert OWNER in asked["memory_keys"], asked
    shown = [user for stage, user in sent if stage.startswith("ask_synthesize")]
    assert any(PRICE in user and VERSIONS[-1] in user for user in shown), sent
    sent.clear()
    synthesized = await _answered(w, "x", "knowledge.synthesize", synthesize, mcp=mcp)
    assert (synthesized["documents"], synthesized["abstain"]) == (1, False), synthesized
    cited = [c["source_uri"] for c in synthesized["cited_chunks"]]
    assert cited and all(uri.startswith(w.p.public_uri) for uri in cited), synthesized
    assert any(PRICE in user for _, user in sent), sent

    sent.clear()
    unasked = await _answered(w, "r", "memory.ask", ASKED, mcp=mcp)
    unsynthesized = await _answered(w, "r", "knowledge.synthesize", synthesize, mcp=mcp)
    assert OWNER not in unasked["memory_keys"], unasked
    assert OWNER not in {hit["memory_key"] for hit in unasked["results"]}, unasked
    assert (unsynthesized["documents"], unsynthesized["abstain_reason"]) == (0, "no_chunks")
    for text in (PRICE, *VERSIONS):
        assert not any(text in user for _, user in sent), (text, sent)
    for answer in (unasked, unsynthesized):
        shown_r = json.dumps(answer)
        assert PRICE not in shown_r and not any(v in shown_r for v in VERSIONS), answer
        assert per_item_entry(answer) is None and withheld_count(answer) == 0, answer
