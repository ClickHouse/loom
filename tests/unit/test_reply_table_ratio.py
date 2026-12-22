"""What a table costs beside objects: on the shared reply set of twenty document hits
(`tests.fixtures.read_surface.document_hits`) asked for every hit field but `content`,
a `format: "table"` reply takes at most 70% of the characters of the objects reply, as
MCP sends it (the text block after the lean trim) and as HTTP sends it (compact JSON).
The ratios with whole passages and with 300-character snippets are printed, not gated."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import hit_evidence
from server.knowledge.app.bm25 import tokenize
from server.transport.lean_results import mcp_op_result, tool_text
from server.transport.reply_shaping import shaped
from tests.fixtures.read_surface import document_hits

OP = "knowledge.search"
QUERY = "rollback window"
NO_CONTENT = [name for name in _SearchHit.model_fields if name != "content"]


def _input(**fields: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput.model_validate(
        {"org": "acme", "namespace": "team", "query": QUERY, **fields}
    )


def _body(snippet_chars: int | None = None) -> dict[str, Any]:
    hits = document_hits()
    assert len(hits) == 20
    terms = tokenize(QUERY)
    hit_evidence.place_snippets(hits, chars=snippet_chars, contains=None, whole=False, terms=terms)
    hit_evidence.snip(hits)
    return KnowledgeSearchOutput(results=hits, embedding_model="m").model_dump(mode="json")


def _http(body: dict[str, Any], asked: KnowledgeSearchInput) -> int:
    return len(json.dumps(shaped(body, OP, asked), separators=(",", ":")))


def _mcp(body: dict[str, Any], asked: KnowledgeSearchInput) -> int:
    leaned = mcp_op_result(OP, body, {"query": QUERY}, None)
    return len(tool_text(KnowledgeSearchOutput, shaped(leaned, OP, asked)))


def _ratios(body: dict[str, Any], **fields: Any) -> dict[str, float]:
    objects, table = _input(**fields), _input(format="table", **fields)
    return {
        "mcp": _mcp(body, table) / _mcp(body, objects),
        "http": _http(body, table) / _http(body, objects),
    }


@pytest.mark.parametrize("transport", ["mcp", "http"])
def test_a_table_without_content_takes_at_most_seventy_percent_of_the_objects(transport: str):
    assert _ratios(_body(), fields=NO_CONTENT)[transport] <= 0.70


def test_the_ratios_with_passage_text_are_reported(capsys: pytest.CaptureFixture[str]):
    for label, body in (("whole passages", _body()), ("snippet_chars 300", _body(300))):
        ratios = _ratios(body)
        with capsys.disabled():
            print(
                f"\ntable/objects, {label}: " + ", ".join(f"{k} {v:.2f}" for k, v in ratios.items())
            )
        assert all(0 < r < 1 for r in ratios.values())
