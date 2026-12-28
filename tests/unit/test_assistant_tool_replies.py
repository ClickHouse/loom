"""The assistant asks every read for a reply within its tool result bound, and shows the
model a reply past its budget, which names how to narrow the call, and an expired page,
which names the fresh search to run, as refusals it can correct. A call that repeats one
already sent is answered with that call's id. A refusal the model cannot correct ends the
answer."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.assistant.app import tools
from server.core.errors import AssistantUpstreamError
from server.settings import settings
from server.transport.mcp_outcome import PAGE_EXPIRED_TEXT, page_expired_result
from tests.unit._assistant_script import tool_call, unlabelled


def _reply_chars() -> int:
    """The reply budget every read is sent: the result bound less the transport's headroom."""
    return settings.assistant_max_tool_result_chars - tools.RESULT_HEADROOM_CHARS


def _sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The arguments of each tool request, answered with no hits."""
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        sent.append(arguments)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    return sent


def test_an_assistant_read_asks_for_a_reply_within_its_result_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _sent(monkeypatch)
    native = tools.Tools("acme", "team", "token", "run")
    asyncio.run(tool_call(native, "loom_memory_search", {"query": "policy"}, origin="model_tool"))
    assert sent[0]["reply_chars"] == _reply_chars()


def test_a_long_document_comes_back_cut_within_the_result_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200,000-character document, which once ended the answer past the tool result
    bound, is read as the tool's answer: the MCP call fits it to the `reply_chars` the
    assistant sends, the bound less what the transport adds after fitting."""
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput
    from server.transport import gates, mcp_call
    from tests.unit.test_loom_search_mcp_render import ORG, _make_harness, _principal

    _make_harness(monkeypatch)
    content = "".join(f"policy line {i:06d}\n" for i in range(10_527))
    assert len(content) >= 200_000
    document = KnowledgeGetOutput(
        found=True, source_uri="doc/handbook", title="Handbook", content=content
    )

    async def handled(*_args: Any, **_kwargs: Any) -> KnowledgeGetOutput:
        return document

    monkeypatch.setattr(gates, "handled", handled)

    def client(**kw: Any) -> httpx.AsyncClient:
        async def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            out = await mcp_call._call_tool(
                body["id"], body["params"], _principal(), "loom-assistant", "", "assistant"
            )
            return httpx.Response(200, json=out)

        return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url=kw["base_url"])

    monkeypatch.setattr(tools, "new_client", client)
    tool = tools.Tools(ORG, "team", "token", "run")
    receipt = asyncio.run(
        tool_call(tool, "loom_fetch", {"source_uri": "doc/handbook"}, origin="model")
    )
    result = receipt.result
    assert receipt.arguments["reply_chars"] == _reply_chars()
    assert result["truncated"] is True and result["cut"]["reason"] == "reply_budget"
    assert content.startswith(result["content"]) and 0 < len(result["content"]) < len(content)
    assert len(json.dumps(result, ensure_ascii=False)) <= settings.assistant_max_tool_result_chars


def _answering(monkeypatch: pytest.MonkeyPatch, *results: dict[str, Any]) -> None:
    """Each `tools/call` answered with the next of `results`, in order."""
    left = iter(results)

    def client(**kw: Any) -> httpx.AsyncClient:
        async def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": next(left)})

        return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url=kw["base_url"])

    monkeypatch.setattr(tools, "new_client", client)


def _called(arguments: dict[str, Any], name: str = "loom_fetch") -> tools.CallRecord:
    tool = tools.Tools("acme", "team", "token", "run")
    return asyncio.run(tool_call(tool, name, arguments, origin="model_tool"))


def test_a_reply_past_its_budget_is_the_tools_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "reply_chars 2000 is below the 9100 characters this reply needs. Retry with ..."
    _answering(
        monkeypatch,
        {
            "content": [{"type": "text", "text": text}],
            "isError": True,
            "structuredContent": {
                "code": "VALIDATION_FAILED",
                "reason": "reply_budget_too_small",
                "min_reply_chars": 9_100,
                "category": "input",
            },
        },
    )
    record = _called({"source_uri": "doc/a"})
    assert (record.outcome, record.receipt) == ("recoverable", None)
    assert record.result == {"error": {"code": "VALIDATION_FAILED", "message": text}}


def test_an_expired_page_is_the_tools_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the `isError` result an MCP search answers an expired page with ends the
    answer instead of telling the model to run the search again."""
    _answering(monkeypatch, page_expired_result())
    page = {"page": "page/x@3", "query": "deploy runbook"}
    assert _called(page, "loom_knowledge_search").result == {
        "error": {"code": "PAGE_EXPIRED", "message": PAGE_EXPIRED_TEXT}
    }


def _structured(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [], "isError": False, "structuredContent": payload}


def test_after_an_expired_page_the_search_runs_again_and_its_page_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the search an expired page names, or the page that search parks under the
    same handle while its hits have not changed, is answered as a repeat, or when the
    expiry also frees another search of the answer."""
    follow = {
        "page": "page/0123456789abcdef0123@0",
        "org": "acme",
        "namespace": "team",
        "query": "deploy runbook",
        "reply_chars": 4_000,
    }
    cut = {"results": [{"source_uri": "doc/runbook"}], "cut": {"next": {"arguments": follow}}}
    rest = {"results": [{"source_uri": "doc/deploy"}]}
    other = {"results": [{"source_uri": "doc/rollback"}]}
    _answering(
        monkeypatch,
        _structured(cut),
        _structured(other),
        page_expired_result(),
        _structured(cut),
        _structured(rest),
    )
    tool = tools.Tools("acme", "team", "token", "run")

    def call(arguments: dict[str, Any], call_id: str) -> dict[str, Any]:
        record = asyncio.run(
            tool_call(tool, "loom_knowledge_search", arguments, origin="model", call_id=call_id)
        )
        return record.result

    assert call({"query": "deploy runbook"}, "c1") == cut
    assert call({"query": "rollback plan"}, "c2") == other
    assert call(follow, "c3")["error"]["code"] == "PAGE_EXPIRED"
    # The expiry frees only the search it continues.
    assert call({"query": "rollback plan"}, "c4") == {"repeat_of": "c2"}
    assert call({"query": "Deploy  runbook"}, "c5") == cut
    assert call(follow, "c6") == rest
    # A page that was read is a completed request again.
    assert call(follow, "c7") == {"repeat_of": "c6"}


def test_each_cursor_of_a_search_is_another_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a search's `cursor` is left out of its repeat key, which refuses the page
    a code search's cursor reads as a repeat of the search."""
    sent = _sent(monkeypatch)
    tool = tools.Tools("acme", "team", "token", "run")

    def call(arguments: dict[str, Any]) -> tools.CallRecord:
        return asyncio.run(tool_call(tool, "loom_code_search", arguments, origin="model"))

    call({"query": "token refresh"})
    first = call({"query": "token refresh", "cursor": "c1"})
    call({"query": "token refresh", "cursor": "c2"})
    assert [a.get("cursor") for a in sent] == [None, "c1", "c2"]
    again = call({"query": "Token  refresh", "cursor": "c1"})
    assert again.result == {"repeat_of": first.call_id}
    assert len(sent) == 3


@pytest.mark.parametrize("name", ["loom_help_search", "loom_code_search", "loom_memory_get"])
def test_a_page_is_refused_on_a_tool_that_takes_none(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Fails when a tool whose input declares no `page` accepts one, which on a search
    would also run the same search again under another repeat key."""
    sent = _sent(monkeypatch)
    tool = tools.Tools("acme", "team", "token", "run")
    with pytest.raises(AssistantUpstreamError, match="outside its bounded schema"):
        asyncio.run(tool_call(tool, name, {"query": "x", "page": "page/x@0"}, origin="model"))
    assert sent == []


def test_the_rows_after_a_cut_document_list_are_read_by_its_cut_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `cursor` a cut `knowledge.list` reply names in `cut.next` (the call's
    arguments with the cursor after the last row kept, `document_reads.list_resume`) is
    refused as an input outside the tool's schema."""
    sent = _sent(monkeypatch)
    tool = tools.Tools("acme", "team", "token", "run")
    first = asyncio.run(tool_call(tool, "loom_knowledge_list", {"limit": 50}, origin="model"))
    follow = {**first.arguments, "cursor": "c1"}
    asyncio.run(tool_call(tool, "loom_knowledge_list", follow, origin="model"))
    assert sent[1] == follow


@pytest.mark.parametrize(
    "structured",
    [
        {"code": "INTERNAL_ERROR"},
        {"code": "BACKEND_UNAVAILABLE", "status": 503, "category": "dependency"},
        {"message": "no code"},
        None,
    ],
)
def test_a_refusal_the_model_cannot_correct_ends_the_answer(
    monkeypatch: pytest.MonkeyPatch, structured: dict[str, Any] | None
) -> None:
    _answering(
        monkeypatch,
        {
            "content": [{"type": "text", "text": "refused"}],
            "isError": True,
            "structuredContent": structured,
        },
    )
    with pytest.raises(AssistantUpstreamError, match="failed or was refused") as ended:
        _called({"source_uri": "doc/a"})
    assert ended.value.extra["reason"] == "tool_failed"
