"""tools/list compact profile: invocation-critical fields only."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from typing import Any

import pytest

from server.transport.mcp_parity import PARITY_TOOLSETS
from server.transport.mcp_schemas import (
    apply_schema_profile,
    compact_description,
    compact_descriptor,
    compact_input_schema,
)
from tests.unit.mcp_listing import listed_tools

FULL = {
    "name": "loom_memory_set",
    "description": (
        "Save a fact to Loom — shared across tools. **Use Loom for cross-tool facts.**\n\n"
        "**Call this proactively whenever the user states a fact.** Long guidance follows "
        "for several paragraphs about triggers, dedupe and key naming."
    ),
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
    "inputSchema": {
        "type": "object",
        "required": ["memory_key", "value"],
        "properties": {
            "memory_key": {
                "type": "string",
                "title": "Memory Key",
                "description": "Stable key. Use snake_case; include the project token. Examples: a_b.",
            },
            "value": {
                "anyOf": [{"type": "string"}, {"type": "object", "additionalProperties": True}]
            },
            "top_k": {
                "type": ["integer", "string"],
                "default": 5,
                "minimum": 1,
                "maximum": 25,
                "examples": [5, 10],
            },
            "mode": {"type": "string", "enum": ["a", "b"], "default": "a"},
        },
        "$defs": {"X": {"type": "object", "properties": {"y": {"type": "string", "title": "Y"}}}},
    },
    "outputSchema": {"type": "object", "properties": {"version": {"type": "integer"}}},
}


def test_description_is_first_paragraph_without_markdown_bold():
    d = compact_description(FULL["description"])
    assert d == "Save a fact to Loom — shared across tools. Use Loom for cross-tool facts."
    assert compact_description("") == ""


def test_long_first_paragraph_is_cut_at_a_sentence_boundary():
    text = ("First sentence about the tool. " * 20).strip()
    d = compact_description(text)
    assert len(d) <= 281 and d.endswith(".")


def _field(text: str) -> str:
    """A field's description in the compact shape."""
    return compact_input_schema({"description": text})["description"]


def test_a_cut_inside_a_code_span_ends_before_the_span():
    """Fails when a compact description keeps half a code span, which names half an
    identifier: at the cut by length, at a cut on a comma the span holds, and at a stop it
    holds, which ends no sentence."""

    lead = "Whether " + "word " * 15 + "is refused with 403"
    assert _field(lead + " `AUTH_INSUFFICIENT_FOR_A_REVIEW` and the reason") == lead + "…"
    lead = "Takes " + "word " * 15 + "as the pair"
    assert _field(lead + " `first_value, second_value` of the row it reads") == lead + "…"
    # Backticks that do not pair in the whole text are cut as any other text.
    unpaired = "Whether " + "word " * 15 + "is refused with 403 `AUTH_INSUFFICIENT and the reason"
    assert _field(unpaired) == unpaired[:120] + "…"
    whole = "Reads the pair `first. second` of it."
    assert _field(whole + " Then more.") == whole
    first = "Reads " + "word " * 30 + "rows."
    told = compact_description(first + " It takes `first. second` of " + "word " * 30 + "it")
    assert told == first


def test_a_cut_by_length_renders_no_full_stop_before_its_ellipsis():
    """Fails when a compact description keeps a full stop before the "…": a stop inside a
    token at the limit, and a stop before the bracket of a code span the cut falls inside."""

    lead = "Checks " + "word " * 22
    assert len(lead + "v1.") == 120
    assert _field(lead + "v1.2 of the row and more of it") == lead + "v1…"
    lead = "Whether " + "word " * 15 + "is refused with 403"
    assert _field(lead + ".(`AUTH_INSUFFICIENT_FOR_A_REVIEW` and the reason)") == lead + "…"


def test_a_sentence_that_ends_at_the_limit_is_kept_with_its_stop():
    """Fails when a paragraph whose sentence fits, its stop the last character of the
    limit, is cut and ends "…" as if the sentence went on. One character more is a cut."""
    first = "Reads " + "word " * 20 + "rows. "
    second = "It " + "word " * 32 + "ends"
    assert len(first + second + ".") == 280
    told = compact_description(first + second + ". A third sentence follows.")
    assert told == first + second + "."
    longer = compact_description(first + second + "s. A third sentence follows.")
    assert longer == first + second + "s…"


def test_a_cut_ends_before_an_e_g_or_i_e_that_introduces_nothing():
    """Fails when a compact description ends on "e.g" or "i.e", with or without its stop:
    at the cut by length of a description and of a field, with the bracket the abbreviation
    opens in, before a code span the cut falls inside, and at a comma after it."""
    lead = "Reads " + "word " * 20 + "rows. It " + "word " * 31 + "ones"
    assert compact_description(lead + " (e.g. the first of them") == lead + "…"
    for lead, abbreviation in (
        ("Whether " + "word " * 21 + "of", "i.e."),
        ("Whether " + "word " * 21 + "a", "(e.g."),
        ("Whether " + "word " * 21 + "a", "[E.g."),
    ):
        text = f"{lead} {abbreviation} the first of them and more"
        assert text[:120].endswith(abbreviation)
        assert _field(text) == lead + "…"
    lead = "Whether " + "word " * 15 + "is refused with"
    assert _field(lead + " (e.g. `AUTH_INSUFFICIENT_FOR_A_REVIEW`) and more") == lead + "…"
    lead = "Whether " + "word " * 19 + "of"
    assert _field(lead + " (e.g., the first of them and more") == lead + "…"


@pytest.mark.parametrize("mark", list(",;:—-/(["))
def test_a_cut_by_length_ends_on_the_word_before_a_mark(mark: str):
    """Fails when a compact description cut by length keeps the mark that is the cut's
    last character before its "…": punctuation, or a bracket that opens there."""
    lead = "Checks " + "word " * 22 + "vv"
    text = lead + mark + " 2 of the row and more of it"
    assert text[119] == mark
    assert _field(text) == lead + "…"


def test_a_sentence_does_not_end_at_the_stop_of_e_g_or_i_e():
    """Fails when a field's one sentence, or the last sentence a description keeps, ends
    at the stop of "e.g." or "i.e.", which ends no sentence."""
    assert _field("Rewrite the value (e.g. the text). Default: none.") == (
        "Rewrite the value (e.g. the text)."
    )
    assert _field("Rewrite the value, i.e. the text of it. Default: none.") == (
        "Rewrite the value, i.e. the text of it."
    )
    assert _field("E.g. `ci` or `iso`. Every process sets one.") == "E.g. `ci` or `iso`."
    # A description ends at its last sentence end in the second half of the limit, not at
    # an abbreviation after it.
    first = "Reads " + "word " * 30 + "rows."
    told = compact_description(first + " It takes them (e.g. the first of " + "word " * 30 + "it")
    assert told == first


def _descriptions(node: Any) -> Iterator[str]:
    """Every `description` under a compact descriptor, the tool's and each field's."""
    if isinstance(node, list):
        for value in node:
            yield from _descriptions(value)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                yield value
            else:
                yield from _descriptions(value)


def test_no_listed_compact_description_ends_on_an_abbreviation_or_a_mark():
    """Fails when a description a compact listing sends, a tool's or a field's, ends on
    "e.g." or "i.e.", or has punctuation or an opening bracket before its "…"."""
    abbreviation = re.compile(r"(?:^|[ (\[])(?:[eE]\.g|[iI]\.e)\.?…?$")
    mark = re.compile(r"[.,;:—\-/(\[]…$")
    tools = [
        tool
        for toolset in PARITY_TOOLSETS
        for tool in listed_tools(toolset, "compact", code=True).values()
    ]
    told = {text for tool in tools for text in _descriptions(tool)}
    # The walk reaches the fields: more texts than the tools' own descriptions, and a
    # field whose first sentence holds an "e.g." reads to that sentence's end.
    assert len(told) > len({tool["description"] for tool in tools})
    assert (
        "Rewrite the value on the destination (e.g. the claim-first text that replaces a "
        "JSON blob)."
    ) in told
    assert sorted(t for t in told if abbreviation.search(t) or mark.search(t)) == []


def test_input_schema_keeps_the_argument_tree_and_constraints_only():
    c = compact_input_schema(FULL["inputSchema"])
    assert c["required"] == ["memory_key", "value"]
    assert set(c["properties"]) == {"memory_key", "value", "top_k", "mode"}
    assert c["properties"]["top_k"] == {
        "type": ["integer", "string"],
        "default": 5,
        "minimum": 1,
        "maximum": 25,
    }
    assert c["properties"]["mode"]["enum"] == ["a", "b"]
    assert "title" not in c["properties"]["memory_key"]
    assert c["properties"]["memory_key"]["description"] == "Stable key."  # one sentence
    assert "title" not in c["$defs"]["X"]["properties"]["y"]
    assert c["properties"]["value"]["anyOf"][1] == {"type": "object", "additionalProperties": True}


def test_descriptor_drops_output_schema_and_is_much_smaller():
    c = compact_descriptor(FULL)
    assert (
        "outputSchema" not in c
        and c["name"] == FULL["name"]
        and c["annotations"] == FULL["annotations"]
    )
    assert len(json.dumps(c)) < 0.75 * len(
        json.dumps(FULL)
    )  # toy fixture; the live listing test asserts <0.55
    assert apply_schema_profile([FULL], "full") == [FULL]
    assert apply_schema_profile([FULL], "compact") == [c]


def test_tools_list_honours_the_profile_argument_and_setting(monkeypatch):
    from server.settings import settings
    from server.transport import mcp_tools as mt

    monkeypatch.setattr(settings, "mcp_toolset", "all", raising=False)
    monkeypatch.setattr(settings, "mcp_code_tools", True, raising=False)
    monkeypatch.setattr(settings, "mcp_schema_profile", "standard", raising=False)
    standard = asyncio.run(mt._tools_descriptor())
    full = asyncio.run(mt._tools_descriptor(schema_profile="full"))
    compact = asyncio.run(mt._tools_descriptor(schema_profile="compact"))
    assert (
        [t["name"] for t in full] == [t["name"] for t in compact] == [t["name"] for t in standard]
    )
    assert all("outputSchema" in t for t in full) and not any("outputSchema" in t for t in compact)
    assert not any("outputSchema" in t for t in standard), "the default has no outputSchema"
    fb, cb = len(json.dumps(full)), len(json.dumps(compact))
    assert cb < 0.55 * fb, f"compact {cb} vs full {fb}"
    monkeypatch.setattr(settings, "mcp_schema_profile", "compact", raising=False)
    assert asyncio.run(mt._tools_descriptor()) == compact, "setting selects the default"
    assert asyncio.run(mt._tools_descriptor(schema_profile="bogus")) == compact, (
        "unknown falls back to the default"
    )


def test_structured_what_when_descriptions_keep_what_and_when_lines():
    text = (
        "WHAT: Fetch one memory by exact `memory_key`.\n"
        "WHEN: The user names a key explicitly.\n"
        "WHEN NOT: Don't call for natural-language recall — that's loom_search.\n"
        "ARGS: Just the memory_key."
    )
    assert compact_description(text) == (
        "WHAT: Fetch one memory by exact `memory_key`. WHEN: The user names a key explicitly."
    )
