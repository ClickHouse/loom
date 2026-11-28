"""The hook contract uses requests and replies served by the existing wire models."""

import json
from pathlib import Path

import pytest

from server.code.api.models_search import CodeSearchOutput
from server.code.api.models_symbol import (
    CodeCallersInput,
    CodeCallersOutput,
    CodeImpactInput,
    CodeImpactOutput,
    CodeSymbolInput,
    CodeSymbolOutput,
)
from server.code.app.index.ingest_parse import parse_file
from server.code.app.search import priors
from server.code.domain.extract import lang_detect, treesitter
from server.code.domain.extract.chunker import chunk_file
from server.settings import Settings

_FIXTURES = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/tests/fixtures"
# The languages whose functions and classes the index chunks one by one.
_SYMBOL_LANGUAGES = {"python", "cpp", "typescript", "javascript", "go", "rust", "java"}
_PY = b'''\
import os
from helpers import retry

LIMITS = {"attempts": 3, "backoff_seconds": 2, "deadline_seconds": 30, "jitter": True}


def upload(bucket, key):
    """Send one object."""
    return retry(lambda: os.stat(key), LIMITS)


class Uploader:
    """Sends objects to one bucket."""

    def send(self, key):
        return upload(self.bucket, key)
'''
_RB = b"""\
class S3Uploader
  def upload(bucket, key)
    with_retries(3) { client.put_object(bucket: bucket, key: key) }
  end
end
"""


def _intent() -> dict:
    return json.loads((_FIXTURES / "search-intent.json").read_text())


def test_prompt_pack_reads_a_query_as_the_search_ranking_does():
    """The hook drops an answer of prose or tests the query did not ask for; it must
    read the query as the ranking that lifted them does."""
    wire = _intent()
    assert set(wire["test_words"]) == priors._TEST_INTENT_TOKENS
    assert set(wire["doc_words"]) == priors._DOC_INTENT_TOKENS
    assert (
        wire["long_query_lexemes"] == Settings.model_fields["code_search_query_max_tokens"].default
    )
    assert wire["intent_head_lexemes"] == priors._INTENT_HEAD_LEXEMES
    for case in wire["intent"]:
        asked = (priors.asks_for_tests(case["query"]), priors.asks_for_docs(case["query"]))
        assert asked == (case["tests"], case["docs"]), case["query"]
    for path in wire["prose_paths"]:
        assert priors.is_prose_path(path), path
    for path in wire["not_prose_paths"]:
        assert not priors.is_prose_path(path), path


def test_prompt_pack_asks_for_a_definition_only_where_the_index_extracts_them():
    wire = _intent()

    def language(path: str) -> str:
        return treesitter.lang_for_path(path) or lang_detect.detect_by_extension(path)

    for path in wire["symbol_language_paths"]:
        assert language(path) in _SYMBOL_LANGUAGES, path
    for path in wire["other_language_paths"]:
        assert language(path) not in _SYMBOL_LANGUAGES, path


def test_prompt_pack_knows_every_chunk_kind_of_a_parsed_file():
    pytest.importorskip("tree_sitter_python")
    wire = _intent()
    parsed = parse_file("src/io/upload.py", _PY)
    assert parsed is not None
    kinds = {chunk.kind for chunk in chunk_file(parsed)}
    assert {"function", "class_skeleton", "file_header", "other"} <= kinds
    assert kinds <= {*wire["definition_kinds"], *wire["preamble_kinds"], "other"}
    # A language with no parser has no definition to return: every chunk is `other`.
    text = parse_file("app/services/s3_uploader.rb", _RB)
    assert text is not None
    assert {chunk.kind for chunk in chunk_file(text)} == {"other"}


def test_prompt_pack_typed_fixtures_match_the_server_wire_contract():
    wire = json.loads((_FIXTURES / "code-query-wire.json").read_text())
    models = {
        "code.symbol": (CodeSymbolInput, CodeSymbolOutput),
        "code.callers": (CodeCallersInput, CodeCallersOutput),
        "code.impact": (CodeImpactInput, CodeImpactOutput),
    }
    for op, (request, response) in models.items():
        assert wire["requests"][op].keys() <= request.model_fields.keys()
        parsed = request.model_validate(wire["requests"][op])
        assert parsed.name == "Parser.parse_record"
        assert wire["responses"][op].keys() <= response.model_fields.keys()
        response.model_validate(wire["responses"][op])
        assert wire["empty_responses"][op].keys() <= response.model_fields.keys()
        response.model_validate(wire["empty_responses"][op])
    CodeSearchOutput.model_validate(wire["responses"]["code.search"])

    body_request = CodeSymbolInput.model_validate(wire["symbol_body"]["request"])
    assert body_request.include_body
    assert body_request.token_budget == 600
    CodeSymbolOutput.model_validate(wire["symbol_body"]["response"])
