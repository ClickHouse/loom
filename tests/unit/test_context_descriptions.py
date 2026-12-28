"""The `context` tools' descriptions and `loom_op`'s read-surface text.

Each typed tool says what it is for, when to call it and when not, what it returns, its
limits and one example call, in that order. The compact and plugin profiles keep the
first 280 characters, which hold the purpose and the empty-result sentence. No text names
a value of the caller's, so the listing is the same for every caller, and the limits are
the deployment's live bounds. `loom_op` on a listing with a `context` part routes counts
of documents matching text to document sets, says where issues and releases are read and
names the help call, all within its first 280 characters, and names no write op. Every
`loom_search` text on a profile whose lean pass drops a hit's default `next` says how
such a hit is read.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, cast

import jsonschema
import pytest

from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_CONTEXT_OPS, curated_roster
from server.settings import settings
from server.transport import mcp_op
from server.transport import mcp_tools as mt
from server.transport.mcp_call import _AdmittedCall
from server.transport.mcp_context import CONTEXT_FIXED_SETS, CONTEXT_HIDDEN
from server.transport.mcp_descriptions import (
    CONTEXT_FIELD_DESCRIPTIONS,
    CONTEXT_TOOL_DESCRIPTIONS,
    EMPTY_RESULT_RULE,
    FETCH_ABSENCE_RULE,
    FOUND_FALSE,
    QUERY_ABSENCE_RULE,
    READ_BY_ADDRESS,
)
from server.transport.mcp_schemas import COMPACT_DESCRIPTION_MAX_CHARS, SCHEMA_PROFILES
from tests.unit.mcp_listing import listed_tools
from tests.unit.principals import acting_as, principal

_LINES = ("WHAT", "WHEN", "WHEN NOT", "RETURNS", "LIMITS", "EXAMPLE")
_TYPED = ("loom_search", "loom_fetch", "loom_query")
_CONTEXT_LISTINGS = ("context", "core+context", "coding+context")
_RULES = {
    "loom_search": EMPTY_RESULT_RULE,
    "loom_fetch": FETCH_ABSENCE_RULE,
    "loom_query": QUERY_ABSENCE_RULE,
}
_OPS = {OPERATIONS_BY_NAME[name].mcp_tool_name: name for name in _MCP_CONTEXT_OPS}
# The live bounds each tool's LIMITS line names, in its order: the fetch's items, and its
# items with `links`.
_BOUNDS = {
    "loom_search": ("search_top_k_max",),
    "loom_fetch": ("knowledge_fetch_max_items", "knowledge_links_traverse_max_seeds"),
    "loom_query": ("live_query_max_calls", "live_result_max_bytes", "live_handle_ttl_s"),
}
# Raised bounds, each shown otherwise than its default; a byte bound is shown in MiB.
_RAISED = {
    "search_top_k_max": 250,
    "knowledge_fetch_max_items": 7,
    "knowledge_links_traverse_max_seeds": 60,
    "live_query_max_calls": 40,
    "live_result_max_bytes": 3 * 2**20,
    "live_handle_ttl_s": 120,
}
# The spellings a link filter does not take: `linked_to`, `not_linked` and `relations` are
# the filters, `links` the fetch's option.
_WRONG_LINK_SPELLING = re.compile(r"\b(links?_to|linked_with|related_to|relation)\b")
_LINK_NAMES = frozenset({"linked_to", "not_linked", "links", "relations"})
# What `loom_fetch`'s rule grows by when it points at a coverage summary as the search's
# does: its compact form keeps room for it.
_FETCH_RULE_ROOM = len(f"{EMPTY_RESULT_RULE} {FOUND_FALSE}") - len(FETCH_ABSENCE_RULE)
# Every listing with `loom_search`.
_SEARCH_LISTINGS = (
    *_CONTEXT_LISTINGS,
    *("core", "coding", "atomic", "all", "readonly", "tasks", "tracker"),
)


def _line(text: str, label: str) -> str:
    """The body of the line ``label`` starts."""
    return next(line for line in text.split("\n") if line.startswith(f"{label}:"))[len(label) + 2 :]


def _example(text: str) -> dict[str, Any]:
    return json.loads(_line(text, "EXAMPLE"))


def _texts(schema: Any) -> list[str]:
    """Every property name and description in a schema."""
    if isinstance(schema, list):
        return [t for item in schema for t in _texts(item)]
    if not isinstance(schema, dict):
        return []
    out: list[str] = []
    for key, value in schema.items():
        if key == "description" and isinstance(value, str):
            out.append(value)
        elif key == "properties" and isinstance(value, dict):
            out.extend(value)
            out.extend(_texts(list(value.values())))
        else:
            out.extend(_texts(value))
    return out


def _names(schema: Any) -> set[str]:
    """Every property name in a schema, nested ones included."""
    if isinstance(schema, list):
        return {n for item in schema for n in _names(item)}
    if not isinstance(schema, dict):
        return set()
    own = set(schema["properties"]) if isinstance(schema.get("properties"), dict) else set()
    return own.union(*(_names(v) for v in schema.values()))


def test_every_context_op_has_one_text() -> None:
    assert set(CONTEXT_TOOL_DESCRIPTIONS) == set(_MCP_CONTEXT_OPS)


@pytest.mark.parametrize("toolset", _CONTEXT_LISTINGS)
def test_each_context_description_has_every_line(toolset: str) -> None:
    """On `context` and its unions, each typed tool's text is the six lines in order, one
    of each."""
    tools = listed_tools(toolset)
    for tool in _TYPED:
        lines = tools[tool]["description"].split("\n")
        assert [line.split(":", 1)[0] for line in lines] == list(_LINES), (toolset, tool)


@pytest.mark.parametrize("parent", ["core", "coding", "atomic", "tracker"])
def test_a_parent_tool_keeps_its_tier_text(parent: str) -> None:
    """A union gives the `context` text to its typed tools only: the other part's ops keep
    the text of that part's tier."""
    for name in curated_roster(parent, code_tools=True) or ():
        if name not in _MCP_CONTEXT_OPS:
            union = mt._curated_description(f"{parent}+context", name)
            assert union == mt._curated_description(parent, name), (parent, name)
    for name in _MCP_CONTEXT_OPS:
        text = mt._curated_description(f"{parent}+context", name)
        assert text == mt._curated_description("context", name), (parent, name)


@pytest.mark.parametrize("profile", ["compact", "plugin"])
@pytest.mark.parametrize("toolset", _CONTEXT_LISTINGS)
def test_the_compact_form_keeps_purpose_and_the_empty_result_sentence(
    toolset: str, profile: str
) -> None:
    """The compact and plugin profiles keep the WHAT and WHEN lines whole, within 280
    characters, with the tool's empty-result sentence. Measured on the served text: a
    longer WHAT line would lose the sentence silently. `loom_fetch`'s leave room for its
    rule to point at a coverage summary."""
    full = listed_tools(toolset)
    compact = listed_tools(toolset, profile)
    for tool in _TYPED:
        text = full[tool]["description"]
        kept = compact[tool]["description"]
        assert kept == f"WHAT: {_line(text, 'WHAT')} WHEN: {_line(text, 'WHEN')}", (toolset, tool)
        assert len(kept) <= COMPACT_DESCRIPTION_MAX_CHARS, (toolset, tool)
        assert _RULES[tool] in kept[:COMPACT_DESCRIPTION_MAX_CHARS], (toolset, tool)
    fetch = compact["loom_fetch"]["description"]
    assert len(fetch) + _FETCH_RULE_ROOM <= COMPACT_DESCRIPTION_MAX_CHARS, toolset


@pytest.mark.parametrize("profile", [*SCHEMA_PROFILES, "plugin"])
@pytest.mark.parametrize("toolset", _SEARCH_LISTINGS)
def test_a_listing_whose_hits_drop_the_default_next_says_how_to_read_them(
    toolset: str, profile: str
) -> None:
    """The lean pass leaves out a document hit's `next` that reads its whole document on
    exactly the connections whose `loom_search` text says how such a hit is read
    (`_AdmittedCall.reads_by_address`): a hit without `next` must never reach a reader
    with no way to open it."""
    tools = listed_tools(toolset, profile)
    told = mcp_op.name_ops_for_listing(
        READ_BY_ADDRESS, set(tools), writes=mcp_op.routes_writes(toolset)
    )
    unmarked = told.replace(" (via loom_op)", "")
    says = unmarked in tools["loom_search"]["description"].replace(" (via loom_op)", "")
    call = cast(_AdmittedCall, SimpleNamespace(schema_profile=profile))
    assert _AdmittedCall.reads_by_address(call) is says, (toolset, profile)


@pytest.mark.parametrize("toolset", _CONTEXT_LISTINGS)
def test_each_example_validates_against_its_listed_schema(toolset: str) -> None:
    """The EXAMPLE names only options the tool lists, validates against its input schema
    and is a call its op takes."""
    tools = listed_tools(toolset)
    for tool in _TYPED:
        example = _example(tools[tool]["description"])
        schema = tools[tool]["inputSchema"]
        assert set(example) <= set(schema["properties"]), (toolset, tool)
        assert set(example) <= set(CONTEXT_FIXED_SETS[tool]), tool
        jsonschema.validate(example, schema)
        OPERATIONS_BY_NAME[_OPS[tool]].input_model.model_validate(
            {"org": "acme", "namespace": "team", **example}
        )


@pytest.mark.parametrize("profile", [None, "full", "compact", "plugin"])
@pytest.mark.parametrize("toolset", _CONTEXT_LISTINGS)
def test_link_filters_have_one_spelling(toolset: str, profile: str | None) -> None:
    """A link filter is `linked_to`, `not_linked` or `relations` (`links` on the fetch),
    and no `context` tool's text or option spells one otherwise. Output schemas are
    left out: a memory's own graph edges carry a `relation` field."""
    tools = listed_tools(toolset, profile)
    for tool in (*_TYPED, "loom_op"):
        texts = [tools[tool]["description"], *_texts(tools[tool]["inputSchema"])]
        for text in texts:
            assert not _WRONG_LINK_SPELLING.search(text), (toolset, tool, text)
        linked = {n for n in _names(tools[tool]["inputSchema"]) if "link" in n or "relation" in n}
        assert linked <= _LINK_NAMES, (toolset, tool, linked)
    sources = [
        *CONTEXT_TOOL_DESCRIPTIONS.values(),
        *CONTEXT_FIELD_DESCRIPTIONS.values(),
        *(name for names in CONTEXT_FIXED_SETS.values() for name in names),
        *(name for names in CONTEXT_HIDDEN.values() for name in names),
    ]
    assert not [text for text in sources if _WRONG_LINK_SPELLING.search(text)]


def test_no_description_names_a_caller_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller's listing names neither its org nor its namespace (every caller reads the
    same listing: tests/unit/test_mcp_context_toolset.py), and holds no date. The only
    digits outside an EXAMPLE are the LIMITS numbers, which are the live bounds: with
    each raised, the line shows the new numbers, and no text names a setting."""
    with acting_as(principal(Role.WRITER, org="acme", namespaces=("ns-a",))):
        listed = json.dumps(listed_tools("context"))
    assert not re.search(r"\b(acme|ns-a)\b", listed)
    names = [name for bound in _BOUNDS.values() for name in bound]
    defaults = {name: getattr(settings, name) for name in names}
    for bounds in (defaults, _RAISED):
        for name, value in bounds.items():
            monkeypatch.setattr(settings, name, value)
        for toolset in _CONTEXT_LISTINGS:
            tools = listed_tools(toolset)
            for tool in _TYPED:
                text = tools[tool]["description"]
                assert not re.search(r"\d{4}-\d{2}-\d{2}", text), (toolset, tool)
                lines = [line for line in text.split("\n") if not line.startswith("EXAMPLE:")]
                limits = [
                    str(bounds[name] // 2**20 if name.endswith("_bytes") else bounds[name])
                    for name in _BOUNDS[tool]
                ]
                assert re.findall(r"\d+", "\n".join(lines)) == limits, (toolset, tool)
                # every bound reads as a ceiling but the fetch's with links, named beside it
                for limit in limits[: 1 if tool == "loom_fetch" else None]:
                    assert re.search(rf" at most {limit}\b", _line(text, "LIMITS")), tool
            served = json.dumps(tools)
            assert not [name for name in names if name in served], toolset


@pytest.mark.parametrize("toolset", _CONTEXT_LISTINGS)
def test_every_context_text_carries_the_empty_result_rule(toolset: str) -> None:
    """`loom_search` and `loom_fetch` carry their rule in their first 280 characters and
    `loom_op` carries the search rule. `loom_fetch` does not point to a coverage summary:
    a document read's `coverage` is its extraction report. No text tells an agent an
    empty answer means nothing is there."""
    tools = listed_tools(toolset)
    for tool, rule in _RULES.items():
        assert rule in tools[tool]["description"][:COMPACT_DESCRIPTION_MAX_CHARS], tool
    assert "coverage.summary" not in tools["loom_fetch"]["description"]
    assert EMPTY_RESULT_RULE in tools["loom_op"]["description"]
    served = json.dumps(list(tools.values()))
    assert "holds nothing" not in served and "say so" not in served


@pytest.mark.parametrize(("toolset", "kind"), [("context", "read op"), ("core+context", "op")])
def test_loom_op_on_context_routes_and_names_no_write(toolset: str, kind: str, monkeypatch) -> None:
    """Within its first 280 characters the text routes counts of documents matching text
    to `insights.query` document sets, which that op takes, and facet breakdowns to
    `knowledge.query`, says issues and releases are read with the typed tools and names
    the help call, naming no tracker op. Every op it names is a read the listing routes.
    It names no memory example and no namespace, its example is a call its op takes, and
    the tool stays within 350 tokens."""
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    tools = listed_tools(toolset)
    text = tools["loom_op"]["description"]
    writes = mcp_op.routes_writes(toolset)
    assert text == mcp_op.loom_op_description(set(tools), writes=writes, read_surface=True)
    assert text.startswith(f"Run a Loom {kind} by its dotted name.")
    head = text[:COMPACT_DESCRIPTION_MAX_CHARS]
    for named in (
        "insights.query",
        "doc_sets",
        "knowledge.query",
        "loom_search",
        "loom_fetch",
        '"op": "help"',
    ):
        assert named in head, named
    assert "doc_sets" in OPERATIONS_BY_NAME["insights.query"].input_model.model_fields
    assert "tracker." not in text
    ops = {m for m in re.findall(mcp_op.OP_MENTION, text) if m in OPERATIONS_BY_NAME}
    assert ops == {"insights.query", "knowledge.query", "knowledge.catalog"}
    for name in ops:
        op = OPERATIONS_BY_NAME[name]
        assert op.read_only and mcp_op.reachable(op, toolset), name
        assert op.mcp_tool_name not in tools, name
    assert "memory.related" not in text and "namespace" not in text
    example = json.loads(re.search(r'Example: (\{"op": .*?\}\})', text).group(1))
    assert example["op"] == "knowledge.catalog"
    OPERATIONS_BY_NAME["knowledge.catalog"].input_model.model_validate(
        {"org": "acme", "namespace": "team", **example["arguments"]}
    )
    assert len(json.dumps({**mcp_op.DESCRIPTOR, "description": text})) // 4 <= 350


def test_the_compact_loom_op_on_context_keeps_the_routing() -> None:
    """The compact cut keeps the first line whole and the example call after it. Fails
    when the routing grows long enough to push the example out of the cut."""
    for toolset in _CONTEXT_LISTINGS:
        writes = mcp_op.routes_writes(toolset)
        text = mcp_op.loom_op_description(set(), writes=writes, read_surface=True)
        for profile in ("compact", "plugin"):
            kept = listed_tools(toolset, profile)["loom_op"]["description"]
            assert kept.startswith(text.split("\n")[0]), (toolset, profile)
            assert '"op": "knowledge.catalog"' in kept, (toolset, profile)


def test_other_listings_keep_their_loom_op_text() -> None:
    """A listing with no `context` part keeps the memory example."""
    for toolset in ("core", "coding", "readonly"):
        assert '"op": "memory.related"' in listed_tools(toolset)["loom_op"]["description"]
