"""`?schema_profile=full` declares an `outputSchema` on every tool, and an answer's
`structuredContent` validates against it.

A lean result leaves out empty and default values and a cut answer keeps its nulls, so
the declared schema requires no field and keeps every null its model allows; the
transport adds notes (`namespace_defaulted`, `ignored_args`), so its top level refuses no
extra key. Defaults that say nothing and `additionalProperties: true` go, as from an
input schema. The standard profile declares none.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import jsonschema
import pytest

import server.transport.mcp_call as mcp_call
from server.core.read_envelope import Coverage, LegCoverage
from server.knowledge.api.models_knowledge import FetchItemOut, KnowledgeGetOutput
from server.memory.app.loom_search import handler as handler_mod
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp_tools as mt
from server.transport.mcp_op import LOOM_OP_TOOL_NAME
from server.transport.mcp_schemas import structured_output_schema
from tests.unit.test_loom_search_mcp_render import _make_harness, _principal
from tests.unit.test_mcp_search_reply_budget import _answer

# The two hand-written tools whose output schema is their own: `loom_op` answers as the op
# it routes, `loom_activate` with its primer.
_OWN_SCHEMA = frozenset({LOOM_OP_TOOL_NAME, "loom_activate"})


def _listing(toolset: str, profile: str | None) -> dict[str, dict]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", "core")
    monkey.setattr(settings, "mcp_code_tools", True)
    try:
        tools = asyncio.run(mt._tools_descriptor(toolset=toolset, schema_profile=profile))
    finally:
        monkey.undo()
    return {t["name"]: t for t in tools}


def _keyword(schema: Any, keyword: str, *, _in_properties: bool = False) -> list[Any]:
    """Every value of ``keyword`` in a schema, outside the field names of a `properties`
    mapping."""
    if isinstance(schema, list):
        return [v for item in schema for v in _keyword(item, keyword)]
    if not isinstance(schema, dict):
        return []
    own = [schema[keyword]] if keyword in schema and not _in_properties else []
    nested = [
        v
        for k, item in schema.items()
        for v in _keyword(item, keyword, _in_properties=(k == "properties"))
    ]
    return own + nested


@pytest.mark.parametrize(
    "toolset", ["context", "core+context", "coding+context", "all", "readonly"]
)
def test_full_profile_declares_an_output_schema_on_every_tool(toolset: str) -> None:
    """Every tool declares one on the full profile; each but the two with their own
    requires no field, and none refuses an extra key at its top. The standard profile
    declares none."""
    full = _listing(toolset, "full")
    for name, tool in full.items():
        schema = tool.get("outputSchema")
        assert isinstance(schema, dict), (toolset, name)
        if name in _OWN_SCHEMA:
            continue
        assert "properties" in schema, (toolset, name)
        assert _keyword(schema, "required") == [], (toolset, name)
        assert schema.get("additionalProperties") is not False, (toolset, name)
    assert not [n for n, t in _listing(toolset, None).items() if "outputSchema" in t]


def test_the_output_schema_keeps_the_nulls_its_model_allows() -> None:
    """A deferred item's `found` is null, which a schema folding `bool | None` to `bool`
    would refuse; a field named `required` is a field, not the keyword. A null, empty or
    false default and `additionalProperties: true` say nothing a client would not assume,
    and go; a continuation takes no key but `tool`, `op` and `arguments`."""
    schema = structured_output_schema(KnowledgeGetOutput)
    deferred = FetchItemOut(found=None, source_uri="docs/later.md", deferred=True)
    jsonschema.validate({"found": True, "items": [deferred.model_dump(mode="json")]}, schema)
    found = schema["$defs"]["FetchItemOut"]["properties"]["found"]
    assert {"type": "null"} in found["anyOf"] and "default" not in found
    proposals = structured_output_schema(OPERATIONS_BY_NAME["memory.proposals"].output_model)
    assert _keyword(proposals, "required") == []
    assert any("required" in d.get("properties", {}) for d in proposals["$defs"].values())
    for op in OPERATIONS_BY_NAME.values():
        shaped = structured_output_schema(op.output_model)
        defaults = _keyword(shaped, "default")
        assert not [d for d in defaults if d is None or d is False or d in ("", "-")], op.name
        assert True not in _keyword(shaped, "additionalProperties"), op.name
    cut = {"next": {"tool": "loom_fetch", "arguments": {}, "extra": 1}}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"found": True, "cut": cut}, schema)


def _schema(tool: str) -> dict[str, Any]:
    return _listing("context", "full")[tool]["outputSchema"]


def _validated(tool: str, structured: dict[str, Any]) -> None:
    errors = jsonschema.Draft202012Validator(_schema(tool)).iter_errors(structured)
    assert [f"{list(e.absolute_path)}: {e.message}" for e in errors] == []


def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    params = {"name": tool, "arguments": arguments}
    result = asyncio.run(
        mcp_call._call_tool(1, params, _principal(), "claude-code", "s1", "context", "full")
    )["result"]
    assert result["isError"] is False, result
    return result["structuredContent"]


@pytest.mark.parametrize(
    ("kind", "arguments"),
    [
        ("full", {"query": "q"}),
        ("empty", {"query": "q"}),
        ("tracker", {"query": "q"}),
        ("cut_knowledge", {"query": "q"}),
        ("failed_legs", {"query": "q"}),
        ("full", {"query": "q", "format": "table"}),
        ("full", {"query": "q", "fields": ["ref"]}),
    ],
)
def test_one_call_of_loom_search_validates(
    monkeypatch: pytest.MonkeyPatch, kind: str, arguments: dict[str, Any]
) -> None:
    """A search with hits, with none, with a tracker verdict, with a section cut off or
    failed, and shaped as a table or to some fields."""
    _, state = _make_harness(monkeypatch)
    state["payload"] = kind
    _validated("loom_search", _call("loom_search", arguments))


def test_a_cut_loom_search_answer_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    """An answer the reply budget cut keeps its cut."""
    _make_harness(monkeypatch)

    async def sections(plan: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        cov = Coverage(complete=True, summary="")
        cov.legs.append(LegCoverage(leg="memory", state="searched", hits=12))
        return _answer(12, 900), cov

    monkeypatch.setattr(handler_mod, "search_sections", sections)
    structured = _call("loom_search", {"query": "q", "top_k": 12, "reply_chars": 3_000})
    assert structured["truncated"] is True and structured["cut"]["reason"] == "reply_budget"
    _validated("loom_search", structured)


_DOC: dict[str, Any] = {
    "found": True,
    "source_uri": "docs/runbook.md",
    "namespace": "team",
    "title": "Runbook",
    "content": "Step one.\nStep two.",
    "body_total": 19,
    "line_count": 2,
    "range": {"char_start": 0, "char_end": 19, "line_start": 1, "line_end": 2},
    "complete": True,
    "revision": 3,
    "format": "markdown",
}
_FETCHED: dict[str, KnowledgeGetOutput] = {
    "one document": KnowledgeGetOutput(**_DOC),
    "a missing document": KnowledgeGetOutput(found=False, source_uri="docs/gone.md"),
    "items with a deferral": KnowledgeGetOutput(
        found=True,
        source_uri="",
        items=[
            FetchItemOut(**_DOC),
            FetchItemOut(found=False, source_uri="docs/gone.md", namespace="team"),
            FetchItemOut(found=None, source_uri="docs/later.md", namespace="team", deferred=True),
        ],
        truncated=True,
        cut={
            "reason": "reply_budget",
            "dropped": 1,
            "next": {
                "op": "knowledge.get",
                "arguments": {"items": [{"source_uri": "docs/later.md"}], "reply_offset": 2},
            },
        },
    ),
    "a page of a cut text": KnowledgeGetOutput(
        **{
            **_DOC,
            "content": "Step one.",
            "range": {"char_start": 0, "char_end": 9, "line_start": 1, "line_end": 1},
            "complete": False,
        },
        truncated=True,
        cut={
            "reason": "reply_budget",
            "remaining": 10,
            "next": {
                "op": "knowledge.get",
                "arguments": {"source_uri": "docs/runbook.md", "chars": {"start": 9}},
            },
        },
    ),
}


@pytest.mark.parametrize("case", list(_FETCHED))
def test_one_call_of_loom_fetch_validates(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The lean answer a client is served validates, and so does the op's whole answer,
    nulls included."""
    _make_harness(monkeypatch)
    answer = _FETCHED[case]
    op = OPERATIONS_BY_NAME["knowledge.get"]

    async def handler(_input: Any) -> KnowledgeGetOutput:
        return answer

    replaced = dataclasses.replace(op, handler=handler)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, replaced)
    structured = _call(op.mcp_tool_name, {"source_uri": "docs/runbook.md"})
    if answer.cut is not None:
        assert structured["cut"]["next"]["tool"] == op.mcp_tool_name
    _validated(op.mcp_tool_name, structured)
    _validated(op.mcp_tool_name, answer.model_dump(mode="json"))
