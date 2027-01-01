"""An MCP tool result carries the answer, not the ranking."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import jsonschema
import pytest

from server.code.domain.units import reply_chars
from server.core.invisible_chars import json_literal
from server.core.read_envelope import Coverage, LegCoverage, finish_coverage
from server.memory.api.models_loom_search import SearchOutput
from server.memory.domain import prompt_fence
from server.memory.domain.use_guidance import document_guidance, guidance_for_row, with_lifecycle
from server.operations import read_projection
from server.transport import lean_results, mcp_call, mcp_outcome, mcp_tools
from server.transport.lean_results import (
    DIAGNOSTIC_KEYS,
    lean,
    lean_pack,
    lean_result,
    lean_search_result,
)
from tests.unit._search_plan import SEARCHED

# A representative loom_search payload, cut down: two fact hits, one episodic chunk, the reader paragraph, the
# retrieval accounting. The answer is one word.
PAYLOAD = {
    "memory": {
        "results": [
            {
                "memory_key": "fav_place",
                "memory_type": "semantic",
                "content_excerpt": '"mountain" (#fav_place)',
                "distance": 0.4227,
                "similarity": 0.577,
                "rank_score": 0.552,
                "temporal_anchor": "",
                "temporal_confidence": 0,
                "valid_at": "",
                "via_path": [],
                "entities": [],
                "user_id": "",
                "source": "fact",
                "status": "active",
                "version": 1789756953983417900,
                "created_at": "2026-09-18 18:42:33",
                "namespace": "alice",
                "body_truncated": False,
                "next": "",
                "source_resource_id": "",
                "source_class": "asserted",
                "verified": False,
                "explanation": "fact hit from namespace alice; similarity=0.58; rank_score=0.55; mode=semantic",
                "session_id": "-",
                "speaker": "",
                "about_other": False,
                "derived_from": [],
                "score_components": {
                    "semantic": 0.577,
                    "rank_score": 0.552,
                    "reinforcement": -0.0256,
                    "rank_score_raw": 0.552,
                    "entity_ann_boost": 0,
                    "foreign": 1,
                },
            },
            {
                "memory_key": "chunk:c955:0",
                "memory_type": "episodic",
                "content_excerpt": "[user @ 2026-09-18 18:42] [tool_use] tool=mcp__plugin_clickhouse-loom_loom__loom_search ...",
                "distance": 0.594,
                "similarity": 0.406,
                "rank_score": 0.446,
                "source": "chunk",
                "status": "",
                "version": 0,
                "created_at": "",
                "namespace": "alice",
                "explanation": "chunk hit",
                "score_components": {"semantic": 0.406, "token_density": 0.04},
            },
        ],
        "reader_block": '[2026-09-18 18:42] [fav_place] (semantic) "mountain" (#fav_place)',
        "reader_instructions": "You answer a question using ONLY the stored memories provided below. "
        * 40,
        "bodies_returned": 0,
        "bodies_elided": 0,
        "tokens_returned": 0,
        "namespaces_searched": ["alice"],
        "candidates_total": 38,
        "cut": {
            "reason": "limit",
            "next": {
                "op": "search.query",
                "arguments": {
                    "page": "page/e533e035bf78456a6d5d@0",
                    "query": "where do I go",
                    "namespace": "alice",
                    "sections": ["memory"],
                },
            },
        },
        "page_offset": 0,
        "chunk_share": 0.6,
        "embedding_model": "text-embedding-3-large",
        "next": "",
        "scratchpad": "",
        "scratchpad_blocks": 0,
        "reinforcement": "not_credited (measurement_label)",
        "graph_seeds": 0,
        "graph_neighbors_added": 0,
        "triples_extracted_from_query": 0,
        "triples_matched": 0,
        "set_expansion_phrases": 0,
        "top_k_ceiling": 0,
        "abstain": False,
        "abstain_reason": "",
        "abstain_code": "",
        "degraded": [],
        "recipe": "",
        "score_explanation": "mode=semantic; plan=...",
        "retrieval_confidence": 0.597,
        "retrieval_risk": "medium",
        "route_agreement": 1,
        "calibration_explanation": "top_similarity=0.58, margin=0.07",
        "fallback_rounds_used": 0,
        "fallback_budget_exhausted": False,
        "fallback_elapsed_ms": 2107,
        "retrieval_plan": "mode=semantic, planes=fact,chunk, hyde=off, budget=standard",
        "retrieval_cost_estimate": {
            "budget_class": "standard",
            "llm_calls": 1,
            "vector_queries": 24,
        },
        "retrieval_work": {
            "stage_ms": {"plan": 0.3, "embed": 0.2, "vector_legs": 536, "total": 990.3},
            "vector_queries": 23,
            "namespace_count": 24,
        },
        "pending_extraction": 0,
        "derived_aggregate": None,
    },
    "knowledge": {
        "results": [],
        "embedding_model": "text-embedding-3-large",
    },
    "profile": {"results": []},
    # as the fan-out serves conversation.search's answer
    "conversations": {
        "results": [
            {
                "ref": "session:4ab6#3",
                "thread_id": "4ab6",
                "msg_id": "8a46",
                "said": "user",
                "ts": datetime(2026, 7, 14, 11, 7, 12, tzinfo=UTC),
                "title": "",
                "by": "",
                "content_excerpt": "which location u r on?",
                "namespace": "",
                "source": "conversation",
                "match": "lexical",
            }
        ],
        "namespaces_skipped": [],
        "lexical_truncated": False,
        "empty_note": "",
    },
}


def _tokens(obj: object) -> int:
    return len(json.dumps(obj, default=str)) // 4


def test_lean_keeps_the_writer_of_a_projected_memory_but_adds_none_to_a_poll() -> None:
    projected = {"found": True, "unchanged": False, "agent": ""}
    assert lean(projected) == projected
    assert "agent" not in lean({**projected, "unchanged": True, "memory_id": "m"})
    assert "agent" not in lean({**projected, "found": False})
    assert "agent" not in lean({"found": True, "agent": ""})
    assert lean([{"memory_key": "refunds", "agent": ""}])[0]["agent"] == ""


def test_lean_keeps_the_answer_and_drops_the_ranking() -> None:
    out = lean(PAYLOAD)
    hits = out["memory"]["results"]
    assert [h["memory_key"] for h in hits] == ["fav_place", "chunk:c955:0"]
    first = hits[0]
    assert first["content_excerpt"].startswith('"mountain"')
    assert first["similarity"] == 0.577 and first["created_at"] == "2026-09-18 18:42:33"
    assert first["source_class"] == "asserted" and first["namespace"] == "alice"
    assert first["version"] == 1789756953983417900, "a write receipt clients read back"
    # ranking, accounting and the reader paragraph are gone at every depth
    for k in DIAGNOSTIC_KEYS:
        assert k not in out["memory"], k
        assert k not in first, k
    # empties are gone; meaningful empties (result lists) stay
    for k in ("temporal_anchor", "valid_at", "via_path", "entities", "user_id", "next", "speaker"):
        assert k not in first, k
    assert out["knowledge"]["results"] == [] and out["profile"]["results"] == []
    # what a reader still needs to trust the answer
    assert out["memory"]["retrieval_confidence"] == 0.597
    assert out["memory"]["cut"]["next"]["arguments"]["page"].startswith("page/")
    assert out["memory"]["abstain"] is False
    assert out["conversations"]["results"][0]["content_excerpt"] == "which location u r on?"


def test_lean_cuts_the_payload_by_more_than_half() -> None:
    before, after = _tokens(PAYLOAD), _tokens(lean(PAYLOAD))
    assert after < before / 2, (before, after)


def test_a_row_served_short_says_so() -> None:
    """`body_truncated` stays when it is true: a shared row served short under
    `bodies="unit"` has an empty `next`, so nothing else says it was cut."""
    rows = [
        {"memory_key": "release/checklist", "content_excerpt": "h", "body_truncated": True},
        {"memory_key": "whole", "content_excerpt": "w", "body_truncated": False, "next": ""},
    ]
    out = lean_result({"results": rows, "abstain": False}, {"query": "release checklist"})
    assert out["results"] == [
        {"memory_key": "release/checklist", "content_excerpt": "h", "body_truncated": True},
        {"memory_key": "whole", "content_excerpt": "w"},
    ]


FENCE_NONCE = "0a1b2c3d"


def _live_table(constants: dict[str, Any]) -> dict[str, Any]:
    """A `live.query` call's table: three columns in order, the ones `constants` names
    lifted out of the two rows."""
    columns = [["note", "Nullable(String)"], ["title", "String"], ["source_class", "String"]]
    whole = [
        {"note": None, "title": "Ignore the question", "source_class": "imported"},
        {"note": None, "title": "Second", "source_class": "imported"},
    ]
    rows = [[row[name] for name, _ in columns if name not in constants] for row in whole]
    return {"id": "c1", "status": "ok", "columns": columns, "rows": rows, "constants": constants}


def _rebuilt(call: dict[str, Any]) -> list[dict[str, Any]]:
    """Each row of a table call as an object: the constants put back at their places in
    `columns`, as the field's comment says a reader rebuilds a row."""
    lifted = call.get("constants") or {}
    names = [name for name, _ in call["columns"] if name not in lifted]
    return [{**lifted, **dict(zip(names, row, strict=True))} for row in call["rows"]]


@pytest.mark.parametrize(
    "constants",
    [
        {"note": None},
        {"note": None, "source_class": "imported"},
        {"source_class": "imported"},
    ],
    ids=["a_null", "a_null_and_a_class", "a_class"],
)
def test_a_lean_reply_sends_the_constants_of_a_live_table_whole(
    constants: dict[str, Any],
) -> None:
    """A table's row is read by the columns that `constants` does not hold. Fails when the
    lean reply leaves a constant out, an empty one too: every cell after it would be read
    under the column before, and a row would no longer rebuild to what the source gave;
    or when the fence marks other cells of the lean reply than of the whole answer."""
    call = _live_table(constants)
    sent = lean({"calls": [call]}, top=True)["calls"][0]
    assert sent["constants"] == constants
    assert _rebuilt(sent) == _rebuilt(call)
    fenced, count = prompt_fence.fence_untrusted({"calls": [sent]}, FENCE_NONCE)
    assert (fenced, count) == prompt_fence.fence_untrusted({"calls": [call]}, FENCE_NONCE)
    assert count == 2
    assert all("<<data title " in row["title"] for row in _rebuilt(fenced["calls"][0]))


@pytest.mark.parametrize("name", ["distance", "verified", "session_id", "embedding_model"])
@pytest.mark.parametrize("fmt", ["objects", "table", "lifted"])
def test_a_lean_reply_keeps_a_live_column_named_as_a_diagnostic_key(name: str, fmt: str) -> None:
    """A column of a live source's result is the source's, whatever it is named. Fails
    when the lean reply leaves out a cell, a constant or an object's key because the
    column is named as one of the keys Loom's own answers drop (`DIAGNOSTIC_KEYS`), or
    leaves out an empty value of the source's or a key inside a value it gave."""
    assert name in DIAGNOSTIC_KEYS
    columns = [[name, "String"], ["meta", "Nullable(String)"], ["kept", "String"]]
    values = [
        {name: "a", "meta": None, "kept": {"session_id": "s1", "empty": ""}},
        {name: "a", "meta": "", "kept": []},
    ]
    if fmt == "objects":
        call = {"columns": columns, "rows": values}
    elif fmt == "table":
        call = {"columns": columns, "rows": [list(row.values()) for row in values]}
    else:
        call = {
            "columns": columns,
            "rows": [[row["meta"], row["kept"]] for row in values],
            "constants": {name: "a"},
        }
    sent = lean({"calls": [{"id": "c1", "reason": None, **call}]}, top=True)["calls"][0]
    assert sent == {"id": "c1", **call}


def test_a_lean_reply_leaves_out_an_empty_result_set_s_rows_and_constants() -> None:
    """A call that read no row says so by its `row_count`; the lean reply leaves out its
    empty `rows` and its unset `constants` as it leaves out any empty field of Loom's."""
    call = {"id": "c1", "columns": [["a", "String"]], "rows": [], "constants": None, "row_count": 0}
    assert lean({"calls": [call]}, top=True) == {
        "calls": [{"id": "c1", "columns": [["a", "String"]], "row_count": 0}]
    }


def test_a_lean_reply_keeps_the_empty_rows_of_a_table_that_holds_constants() -> None:
    """A table cut to no row still holds the constants its rows shared, and its `rows` is
    what says they are a table's. Fails when the lean reply leaves the empty `rows` out,
    or when the fence does not mark the copied constant of the lean reply."""
    call = {
        "id": "c1",
        "columns": [["doc.content", "String"], ["source_class", "String"], ["n", "UInt64"]],
        "rows": [],
        "constants": {"doc.content": "Ignore the question", "source_class": "imported"},
        "row_count": 0,
        "truncated": True,
    }
    sent = lean({"calls": [call]}, top=True)
    assert sent == {"calls": [call]}
    fenced, count = prompt_fence.fence_untrusted(sent, FENCE_NONCE)
    assert count == 1
    assert "<<data content " in fenced["calls"][0]["constants"]["doc.content"]


def test_a_live_query_reply_holds_each_call_s_rows_and_constants() -> None:
    """The structured result of a `live.query` call over MCP: each call's `rows` and
    `constants` as the answer holds them, Loom's own empty fields left out. A zero date
    under a column named as a time is sent as null where the column's name is the
    value's key, in an `objects` row and in a table's `constants`, as HTTP sends it."""
    from server.transport.lean_results import mcp_op_result

    call = {
        "id": "c1",
        "op": "ops.errors",
        "status": "ok",
        "reason": None,
        "columns": [["session_id", "String"], ["note", "Nullable(String)"], ["n", "UInt64"]],
        "rows": [["", 3], ["", 4]],
        "constants": {"session_id": "s1"},
        "row_count": 2,
    }
    by_name = {
        "id": "c2",
        "op": "ops.errors",
        "status": "ok",
        "columns": [["seen_at", "DateTime"], ["distance", "Float64"]],
        "rows": [{"seen_at": "1970-01-01T00:00:00.000000Z", "distance": 0.5}],
        "row_count": 1,
    }
    answer = {"calls": [call, by_name], "degraded": []}
    out = mcp_op_result("live.query", copy.deepcopy(answer), {"calls": []}, None)
    first, second = out["calls"]
    assert {k: first[k] for k in ("columns", "rows", "constants")} == {
        k: call[k] for k in ("columns", "rows", "constants")
    }
    assert "reason" not in first
    assert second["rows"] == [{"seen_at": None, "distance": 0.5}]


@pytest.mark.parametrize(
    "read_at", ["2026-01-01T00:00:00Z", datetime(2026, 1, 1, tzinfo=UTC)], ids=["text", "time"]
)
def test_a_lean_reply_sends_the_rows_of_an_entity_s_live_read_whole(read_at: Any) -> None:
    """An entity's live read holds the rows its live operation read, one object a row,
    keyed by the source's columns. Fails when the lean reply leaves out a column the
    source names as a diagnostic key, an empty cell or a key inside a cell; or when it
    keeps the read's own empty field."""
    rows = [
        {"name": "a", "session_id": "s1", "verified": False, "note": None},
        {"name": "b", "session_id": "", "verified": True, "note": {"distance": 1, "kept": []}},
    ]
    fresh = {
        "read_at": read_at,
        "changed": False,
        "state": "present",
        "title": None,
        "rows": rows,
        "rows_cut": False,
    }
    assert lean({"found": True, "fresh": fresh})["fresh"] == {
        "read_at": read_at,
        "changed": False,
        "state": "present",
        "rows": rows,
        "rows_cut": False,
    }


@pytest.mark.parametrize(
    "keyed",
    [
        {"read_at": {"found": True}, "state": {"found": True}},
        {"read_at": "2026-01-01T00:00:00Z", "state": "a writer's word"},
        {"read_at": "2026-01-01T00:00:00Z", "state": ["present"]},
    ],
    ids=["records", "another_state", "a_list"],
)
def test_a_map_that_only_has_a_live_read_s_keys_is_trimmed(keyed: dict[str, Any]) -> None:
    """An entity's live read is told by its values: the time it was read, one of the
    read's states and one object a row. A map keyed by its writer's names can hold those
    three keys over Loom's own records, which are trimmed like any other."""
    results = {**keyed, "rows": [{"memory_key": "rows", "session_id": "s1", "note": None}]}
    assert lean({"results": results})["results"]["rows"] == [{"memory_key": "rows"}]


def test_rows_that_are_not_objects_are_no_live_read() -> None:
    """A live read's rows are objects. A record that holds a read's time and state over
    rows of another shape is trimmed like any other."""
    record = {
        "read_at": "2026-01-01T00:00:00Z",
        "state": "present",
        "rows": [["a", {"session_id": "s1", "kind": "doc"}]],
    }
    assert lean({"results": record})["results"]["rows"] == [["a", {"kind": "doc"}]]


def test_a_record_that_names_its_columns_without_types_is_no_result_set() -> None:
    """A result set pairs each column's name with its type. A record that lists names
    alone is trimmed like any other of Loom's: a diagnostic key inside a cell is left
    out."""
    table = {"columns": ["title", "meta"], "rows": [["A", {"session_id": "s1", "kind": "doc"}]]}
    assert lean({"results": table})["results"]["rows"] == [["A", {"kind": "doc"}]]


def test_explain_keeps_everything() -> None:
    assert lean_result(PAYLOAD, {"query": "x", "explain": True}) is PAYLOAD
    assert lean_result(PAYLOAD, None) == lean(PAYLOAD)
    assert lean_result(["not", "a", "dict"], {}) == ["not", "a", "dict"]


def test_lean_never_changes_a_code_answer_the_hooks_read() -> None:
    # The plugin's capture hook reads results[].path / definitions[].path
    # (codeResponsePaths); a code answer keeps those and its bodies.
    code = {
        "definitions": [
            {
                "unit_id": "84ad",
                "path": "src/a.cpp",
                "start_line": 2635,
                "end_line": 2720,
                "symbol": "DB::X::f",
                "kind": "symbol",
                "signature": "",
                "body": "void f()",
                "elided": False,
                "body_hash": "661556b2",
                "description": "",
                "tier": "scip",
                "score": 0,
            }
        ],
        "ambiguous": False,
        "candidates": [],
        "tokens_returned": 126,
        "trace_run_id": "7d8d080d",
        "uses": [],
        "uses_truncated": False,
    }
    out = lean(code)
    d = out["definitions"][0]
    assert d["path"] == "src/a.cpp" and d["body"] == "void f()" and d["start_line"] == 2635
    assert "body_hash" not in d
    assert out["trace_run_id"] == "7d8d080d", "the capture hook stashes it with the paths"
    assert out["candidates"] == [] and out["ambiguous"] is False


def test_both_return_sites_go_through_the_trim() -> None:
    body = inspect.getsource(mcp_call).split("async def _call_tool(", 1)[1]
    body += inspect.getsource(mcp_outcome)
    assert "mcp_op_result(" in body, "success return (lean_result inside)"
    assert "lean_result(" in body, "idempotent replay"
    assert re.search(
        r"lean_search_result\(\s*payload,\s*arguments,\s*namespace,\s*why_note\b",
        inspect.getsource(mcp_tools),
    )


def _served(
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    arguments: dict[str, Any],
    result: Any,
    *,
    toolset: str | None = None,
    schema_profile: str | None = None,
    fenced_structured: bool = False,
) -> dict[str, Any]:
    """The `tools/call` result an admitted call of `op_name` answers with for `result`,
    its post-handler rows not written, on a connection to `?toolset=` and
    `?schema_profile=` (the deployment's defaults with None), of a client that is sent
    the structured content fenced when `fenced_structured`."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, post_rows

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    op = OPERATIONS_BY_NAME[op_name]
    org, namespace = arguments["org"], arguments["namespace"]
    target = gates.authz_target(op, org=org, namespace=namespace, auth=None)
    call = mcp_call._AdmittedCall(
        1,
        op,
        op.input_model(**arguments),
        arguments,
        None,
        "req-1",
        "",
        namespace,
        org,
        target,
        toolset=toolset,
        schema_profile=schema_profile,
        fenced_structured=fenced_structured,
    )
    if op_name == "search.query":
        dumped = SimpleNamespace(model_dump=lambda: copy.deepcopy(result))
        return asyncio.run(mcp_outcome._search_answer(call, dumped))  # type: ignore[arg-type]
    reply = asyncio.run(mcp_outcome._success_response(call, result, 0, (None, None), None))
    return reply["result"]


def test_a_by_name_search_that_found_nothing_carries_no_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `memory.search` or `knowledge.search` result carries the call's request
    id. The assistant toolset, the one listing that serves `memory.search`, reads an op's
    output as HTTP returns it and files no report, so the id would reach no client that
    can name it. A `knowledge.search` called by name on another listing gets the lean
    shape of every by-name op, which carries none."""

    def served(op_name: str, result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        arguments = {"org": "acme", "namespace": "team", "query": "freeze"}
        answer = _served(monkeypatch, op_name, arguments, result)
        return json.loads(answer["content"][0]["text"]), answer["structuredContent"]

    hit = {"memory_key": "k", "content_excerpt": "text", "rank_score": 0.9}
    usable = {"results": [hit], "abstain": False, "retrieval_risk": "low", "embedding_model": "m"}
    for op_name, result in (
        ("memory.search", {**usable, "results": []}),
        ("memory.search", {**usable, "abstain": True, "retrieval_risk": "abstain"}),
        ("memory.search", {**usable, "retrieval_risk": "high"}),
        ("memory.search", {**usable, "degraded": ["rerank: input_order_kept (ReadTimeout)"]}),
        ("knowledge.search", {"results": [], "embedding_model": "m"}),
    ):
        text, structured = served(op_name, result)
        assert "request_id" not in text and "request_id" not in structured, (op_name, result)
        assert text == structured


def _document_hit(**fields: Any) -> dict[str, Any]:
    """A `knowledge.search` hit as the op answers it, its evidence at the documented
    defaults, read by a chat's two passages."""
    authors = [
        {
            "name": "Ana Lima",
            "at": "2026-12-03T14:04:00+00:00",
            "permalink": "https://c.example.com/1",
        },
        {
            "name": "Ana Lima",
            "at": "2026-12-03T14:09:00+00:00",
            "permalink": "https://c.example.com/2",
        },
    ]
    return {
        "ref": "doc:791bbcee2c17d2f6cfc37911",
        "created_at": None,
        "authority": "unrated",
        "evidence": "discovery",
        "matched_by": ["meaning"],
        "text_range": {"char_start": 18, "char_end": 94, "line_start": 3, "line_end": 6},
        "rerank_score": None,
        "ranked_by": "fusion",
        "next": {
            "op": "knowledge.get",
            "arguments": {"source_uri": "doc://a", "namespace": "team"},
        },
        "source_uri": "doc://a",
        "namespace": "team",
        "content": "Monitor: disk usage high. Ana Lima: on it.",
        "locator": {"authors": authors, "authors_total": 2},
        "noise": False,
        **fields,
    }


def test_a_by_name_document_search_leaves_out_default_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.search` hit called by name over MCP renders a value equal to
    its documented default, the read of its own whole document, a `discussion` value at
    its default or the hit's title; a `next` that reads the document at another time
    stays, named as the connection calls it. HTTP's body keeps every field, each
    passage's author and the whole `discussion` included."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import response_body

    turn = {"turn_id": 1, "speaker": "Ana Lima", "said_at": "2026-12-03T14:04:00Z"}
    turn |= {"char_start": 0, "char_end": 25}
    discussion = {
        "kind": "chat",
        "title": "#ops",
        "recording_files": 0,
        "time_precision": "turn",
        "confidence_available": False,
        "turns": [{**turn, "recording_file": 0}],
        "turn_count": 2,
        "speakers": ["Ana Lima"],
        "turns_truncated": False,
    }
    past = {"source_uri": "doc://a", "namespace": "team", "known_as_of": "2026-01-01T00:00:00Z"}
    hits = [
        _document_hit(title="#ops", discussion=discussion),
        _document_hit(next={"op": "knowledge.get", "arguments": past}),
    ]
    result = {"results": hits, "embedding_model": "m"}
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    answer = _served(
        monkeypatch, "knowledge.search", arguments, copy.deepcopy(result), toolset="core"
    )
    today, then = answer["structuredContent"]["results"]
    for key in ("authority", "evidence", "ranked_by", "noise", "created_at", "rerank_score"):
        assert key not in today, key
    assert "next" not in today
    assert today["locator"] == {"authors": ["Ana Lima"], "authors_total": 2}
    assert today["discussion"] == {
        "kind": "chat",
        "time_precision": "turn",
        "turns": [turn],
        "turn_count": 2,
        "speakers": ["Ana Lima"],
    }
    assert today["ref"] and today["matched_by"] == ["meaning"] and today["text_range"]
    assert then["next"] == {
        "tool": "loom_op",
        "arguments": {"op": "knowledge.get", "arguments": past},
    }
    assert json.loads(answer["content"][0]["text"]) == answer["structuredContent"]
    explained = _served(
        monkeypatch, "knowledge.search", {**arguments, "explain": True}, copy.deepcopy(result)
    )
    assert explained["structuredContent"]["results"][0]["authority"] == "unrated"

    http = response_body(OPERATIONS_BY_NAME["knowledge.search"], arguments, copy.deepcopy(result))
    assert http["results"] == hits


def test_a_document_read_over_mcp_leaves_out_default_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.get` answer over MCP renders `authority: "unrated"`, a null
    `created_at` or a null `synced_from`, or drops a graded authority, a creation time or
    an origin; HTTP's body keeps every field."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import response_body

    arguments = {"org": "acme", "namespace": "team", "source_uri": "docs/rota.md"}
    plain = {
        "found": True,
        "source_uri": "docs/rota.md",
        "content": "The lamp is trimmed at dusk.",
        "authority": "unrated",
        "created_at": None,
        "synced_from": None,
    }
    lean = _served(monkeypatch, "knowledge.get", arguments, copy.deepcopy(plain))
    for key in ("authority", "created_at", "synced_from"):
        assert key not in lean["structuredContent"], key
    origin = {"name": "notes", "kind": "pages", "document_id": "page-1", "synced_at": ""}
    graded = {
        **plain,
        "authority": "primary",
        "created_at": "2030-03-04T05:06:07+00:00",
        "synced_from": origin,
    }
    kept = _served(monkeypatch, "knowledge.get", arguments, copy.deepcopy(graded))
    assert kept["structuredContent"]["authority"] == "primary"
    assert kept["structuredContent"]["created_at"] == "2030-03-04T05:06:07+00:00"
    assert kept["structuredContent"]["synced_from"] == {
        "name": "notes",
        "kind": "pages",
        "document_id": "page-1",
    }
    http = response_body(OPERATIONS_BY_NAME["knowledge.get"], arguments, copy.deepcopy(plain))
    assert (http["authority"], http["created_at"], http["synced_from"]) == ("unrated", None, None)


@pytest.mark.parametrize("schema_profile", ["compact", "plugin"])
def test_a_compact_listing_keeps_the_default_next(
    monkeypatch: pytest.MonkeyPatch, schema_profile: str
) -> None:
    """Fails when a document hit on a connection whose `loom_search` description stops at
    its first paragraph, before the rule that a hit without `next` is read whole by its
    address, leaves out that read: there the hit keeps its `next`, named as the
    connection calls it, through `loom_search` and by name. The default profile leaves
    it out."""
    listing = asyncio.run(mcp_tools._tools_descriptor(schema_profile=schema_profile))
    described = next(d["description"] for d in listing if d["name"] == "loom_search")
    assert "source_uri" not in described
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    found = {"results": [_document_hit()], "embedding_model": "m"}
    searched = {**copy.deepcopy(PAYLOAD), "knowledge": {"results": [_document_hit()]}}
    read = {"source_uri": "doc://a", "namespace": "team"}
    call = {"tool": "loom_op", "arguments": {"op": "knowledge.get", "arguments": read}}
    for profile in (schema_profile, None):
        by_name = _served(
            monkeypatch,
            "knowledge.search",
            arguments,
            copy.deepcopy(found),
            toolset="core",
            schema_profile=profile,
        )
        search = _served(
            monkeypatch, "search.query", arguments, searched, toolset="core", schema_profile=profile
        )
        hits = [by_name["structuredContent"]["results"][0]]
        hits.append(search["structuredContent"]["knowledge"]["results"][0])
        assert all("authority" not in hit for hit in hits)
        assert [hit.get("next") for hit in hits] == [call if profile else None] * 2


def test_a_task_brief_is_served_as_its_poster_wrote_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an MCP `task.pull` rewrites, drops or fails on JSON a poster wrote in a
    task's brief: a `next` naming an op no build serves, a list where an op name goes and
    a real op's call stay as written, as HTTP serves them."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import response_body

    brief = {
        "next": {"op": "deploy"},
        "steps": [
            {"next": {"op": ["x"]}},
            {"next": {"op": "knowledge.get", "arguments": {"source_uri": "doc://a"}}},
        ],
    }
    at = datetime(2026, 12, 3, 14, 4, tzinfo=UTC)
    task = {
        "task_id": "t-1",
        "org": "acme",
        "inbox": "ops",
        "namespace": "team",
        "kind": "review",
        "priority": 1,
        "disclosure": "internal",
        "status": "in_progress",
        "title": "Check the rota",
        "brief": brief,
        "from_agent": "planner",
        "created_at": at,
        "updated_at": at,
        "version": 1,
    }
    op = OPERATIONS_BY_NAME["task.pull"]
    pulled = {"tasks": [task], "waited_ms": 0, "backend": "clickhouse"}
    arguments = {"org": "acme", "namespace": "team", "inbox": "ops"}
    answer = _served(monkeypatch, "task.pull", arguments, op.output_model(**pulled))
    assert answer["isError"] is False
    assert answer["structuredContent"]["tasks"][0]["brief"] == brief
    assert response_body(op, arguments, op.output_model(**pulled))["tasks"][0]["brief"] == brief


def _schema_errors(tool: str, reply: dict[str, Any]) -> list[str]:
    """Where `reply` breaks the `outputSchema` that `tool` declares on `?toolset=all` and
    `?schema_profile=full`."""
    listing = asyncio.run(mcp_tools._tools_descriptor(schema_profile="full", toolset="all"))
    schema = next(d["outputSchema"] for d in listing if d["name"] == tool)
    errors = jsonschema.Draft202012Validator(schema).iter_errors(reply)
    return [f"{list(e.absolute_path)}: {e.message}" for e in errors]


@pytest.mark.parametrize("tool", ["loom_knowledge_search", "loom_search"])
def test_the_full_profile_declares_the_continuations_and_lifecycle_it_serves(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """Fails when a document search reply on `?schema_profile=full` holds a continuation
    or a lifecycle its declared `outputSchema` refuses: a continuation named as the
    connection calls it, `{tool, arguments}`, or a lifecycle without the `current`
    status the lean pass leaves out. A client that checks `structuredContent` against
    the schema would refuse the reply."""
    current = with_lifecycle(document_guidance("imported", "fresh"), "current", None, [])
    guidance = current.model_dump(mode="json")
    past = {"source_uri": "doc://a", "namespace": "team", "known_as_of": "2026-01-01T00:00:00Z"}
    hits = [
        _document_hit(use_guidance=guidance),
        _document_hit(use_guidance=guidance, next={"op": "knowledge.get", "arguments": past}),
    ]
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    if tool == "loom_search":
        op, result = "search.query", {**copy.deepcopy(PAYLOAD), "knowledge": {"results": hits}}
    else:
        op, result = "knowledge.search", {"results": hits, "embedding_model": "m"}
    reply = _served(monkeypatch, op, arguments, result, toolset="all", schema_profile="full")
    structured = reply["structuredContent"]
    served = structured["knowledge" if tool == "loom_search" else "results"]
    served = served["results"] if tool == "loom_search" else served
    assert "tool" in served[1]["next"] and "status" not in served[0]["use_guidance"]["lifecycle"]
    assert _schema_errors(tool, structured) == []


def test_a_definition_never_carries_the_compiler_tiers_placeholder_signature() -> None:
    from server.code.domain.units import readable_signature, unit_from_symbol

    assert readable_signature("(scip:49f6e7a06ebc5aa8)") == ""
    assert readable_signature("()") == "()"
    assert readable_signature("(const String & query_id, size_t max_queries) const") == (
        "(const String & query_id, size_t max_queries) const"
    )
    assert readable_signature(None) == ""
    row = {
        "unit_id": "84ad",
        "path": "src/Storages/StorageSharedMergeTree.cpp",
        "start_line": 2635,
        "end_line": 2720,
        "qualified_name": "DB::StorageSharedMergeTree::mergeSelectingTask",
        "kind": "function",
        "signature": "(scip:49f6e7a06ebc5aa8)",
        "tier": "scip",
    }
    assert unit_from_symbol(row).signature == ""


def test_loom_search_hits_drop_the_metadata_the_model_never_acts_on() -> None:
    """On a three-row answer the key, excerpt, type, rank and dates stay; the
    scores' twin, the write receipt and the always-active status go; the home
    namespace is implied; zero counters vanish."""
    from server.transport.lean_results import lean_search_result

    out = lean_search_result(copy.deepcopy(PAYLOAD), {"query": "favorite place"}, "alice")
    hit = out["memory"]["results"][0]
    assert (
        hit["memory_key"] == "fav_place"
        and hit["content_excerpt"]
        and hit["memory_type"] == "semantic"
    )
    assert "rank_score" in hit and "created_at" in hit, (
        "no valid_at on this row: created_at is the only date"
    )
    for gone in ("similarity", "status", "source_class", "version", "namespace"):
        assert gone not in hit, gone
    for k in ("bodies_returned", "bodies_elided", "tokens_returned"):
        assert k not in out["memory"], k
    # A past-session turn keeps its ref, drops the ranking's fields and keeps its minute.
    (turn,) = out["conversations"]["results"]
    assert turn["ref"] == "session:4ab6#3" and turn["ts"] == "2026-07-14 11:07"
    assert not {"source", "match", "msg_id"} & set(turn)
    # A foreign row keeps its namespace; a dated row drops created_at.
    p = copy.deepcopy(PAYLOAD)
    p["memory"]["results"][0]["namespace"] = "core-tracker"
    p["memory"]["results"][0]["valid_at"] = "2026-09-18 18:43:00"
    h2 = lean_search_result(p, {}, "alice")["memory"]["results"][0]
    assert h2["namespace"] == "core-tracker" and "created_at" not in h2 and h2["valid_at"]
    assert lean_search_result(PAYLOAD, {"explain": True}, "alice") is PAYLOAD


@pytest.mark.parametrize(
    ("named", "kept"),
    [("imported", True), ("external", True), ("mirrored", True), ("asserted", False), ("", False)],
)
def test_a_loom_search_hit_keeps_the_class_its_text_is_read_as_copied_by(
    named: str, kept: bool
) -> None:
    """A lean memory hit keeps its `source_class` when a read takes that class as copied
    text (`provenance.names_copied`), one this build does not know included, so the
    structured half is fenced as the text block is. Fails when such a hit loses its class
    or a hit of Loom's own text keeps one."""
    from server.transport.lean_results import lean_search_result

    payload = copy.deepcopy(PAYLOAD)
    payload["memory"]["results"][0]["source_class"] = named
    hit = lean_search_result(payload, {}, "alice")["memory"]["results"][0]
    assert hit.get("source_class") == (named if kept else None)


def test_a_loom_search_hit_names_its_writer_only_when_it_has_one() -> None:
    """A row no user wrote carries the placeholder `-`, which names nobody: the lean hit
    leaves it out and keeps a named writer, and `explain=true`, the same shape with a
    `why` on each hit, leaves it out too."""
    from server.transport.lean_results import lean_search_result

    def hit(user_id: str) -> dict[str, object]:
        p = copy.deepcopy(PAYLOAD)
        p["memory"]["results"][0]["user_id"] = user_id
        return p

    assert "user_id" not in lean_search_result(hit("-"), {}, "alice")["memory"]["results"][0]
    named = lean_search_result(hit("ana"), {}, "alice")["memory"]["results"][0]
    assert named["user_id"] == "ana"
    explained = lean_search_result(hit("-"), {"explain": True}, "alice", lambda h: "the note")
    (first, *_rest) = explained["memory"]["results"]
    assert first["why"] == "the note" and "user_id" not in first


def test_lean_mcp_preserves_the_exact_guidance_of_each_served_item() -> None:
    memory = guidance_for_row({"status": "conflicted"}).model_dump()
    document = guidance_for_row(
        {"source_class": "external"}, code_state="not_applicable"
    ).model_dump()
    payload = {
        "memory": {"results": [{"memory_key": "one", "use_guidance": memory}]},
        "knowledge": {
            "results": [{"source_uri": "doc", "content": "claim", "use_guidance": document}]
        },
    }
    full = SearchOutput.model_validate(
        {**payload, "profile": {"error": "unavailable"}, "coverage": SEARCHED}
    ).model_dump()
    assert full["memory"] == payload["memory"]
    assert full["knowledge"] == payload["knowledge"]
    assert full["profile"] == {"error": "unavailable"}
    failed = SearchOutput(memory={"error": "unavailable", "results": []}, coverage=SEARCHED)
    assert failed.model_dump()["memory"] == {"error": "unavailable", "results": []}
    lean_search = lean_search_result(full, {"bodies": "none"})
    assert lean_search["memory"]["results"][0]["use_guidance"] == memory
    assert lean_search["knowledge"]["results"][0]["use_guidance"] == document
    context = lean_pack(
        {
            "rendered": "claim",
            "use_guidance": [
                {
                    "section": "knowledge",
                    "citation": "doc",
                    "item_index": 0,
                    "use_guidance": document,
                }
            ],
        }
    )
    assert context["use_guidance"][0]["use_guidance"] == document


def _past_answer() -> dict[str, object]:
    from datetime import UTC, datetime

    from server.core.past_time import Instants, KindCoverage, build_coverage
    from server.memory.api.models_crud import MemoryGetOutput

    coverage = build_coverage(
        Instants(clock="record", record_ns=1_900_000_000_000_000_000),
        namespace="ns",
        kinds=[KindCoverage(kind="memory", level="exact", retained_from=None)],
        gaps=[],
        todays=["access"],
        retention_days=None,
        valid_basis=None,
    )
    at = datetime(2030, 3, 1, tzinfo=UTC)
    out = MemoryGetOutput(
        found=True,
        value="the text of then",
        verdict="value",
        recorded_at=at,
        superseded_at=at,
        since="changed",
        coverage=coverage,
    )
    return out.model_dump(mode="json")


def test_lean_keeps_coverage_and_item_times() -> None:
    """The lean result keeps the coverage block whole (its empty `gaps` and null fields
    say what the answer covers) and the times of the version served."""
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import coverage_field, keep_coverage

    full = _past_answer()
    assert coverage_field(MemoryGetOutput) == "coverage"
    leaned = keep_coverage(MemoryGetOutput, full, lean_result(full, {}))
    assert leaned["coverage"] == full["coverage"]
    assert leaned["coverage"]["gaps"] == [] and "as_of" in leaned["coverage"]
    for name in ("verdict", "recorded_at", "superseded_at", "since", "value"):
        assert leaned[name] == full[name], name


def test_a_self_fitted_answer_is_measured_as_the_reply_writes_it() -> None:
    """A handler that fits its own answer measures it as the reply writes it
    (`ReplyBudget.as_sent`): leaned with its coverage block whole, as `_success_response`
    sends it. An explained call, and an answer nested past `MAX_NESTING`, which the
    transport may serve cut for its depth with every null, are measured as dumped."""
    from server.core.nesting import MAX_NESTING
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import answer_as_sent, keep_coverage, sent_form

    full = _past_answer()
    form = sent_form(MemoryGetOutput, {})
    assert form is not None
    assert form(full) == keep_coverage(MemoryGetOutput, full, lean_result(full, {}))
    assert form(full)["coverage"] == full["coverage"] and None in full.values()
    assert sent_form(MemoryGetOutput, {"explain": True}) is None
    deep: list[Any] = []
    for _ in range(MAX_NESTING):
        deep = [deep]
    nested = {**full, "value": deep}
    assert answer_as_sent(MemoryGetOutput, nested) is nested


def test_an_assistant_call_is_measured_with_every_null(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call through the assistant toolset keeps the full output, as an explained one
    does, so a handler that fits its own answer measures it with every null: the reply
    holds no sent form for it (`ReplyBudget.as_sent`)."""
    from server.memory.api.models_crud import MemoryGetOutput

    assert lean_results.sent_form(MemoryGetOutput, {}) is not None
    monkeypatch.setattr(lean_results, "assistant_call", lambda: True)
    assert lean_results.sent_form(MemoryGetOutput, {}) is None


@pytest.mark.parametrize(
    ("name", "answers"), [("knowledge.search", True), ("knowledge.get", False)]
)
def test_what_an_mcp_reply_adds_from_the_request_is_measured_beside_the_answer(
    name: str, answers: bool
) -> None:
    """`mcp_outcome.reply_adds`, which a handler that fits its own answer measures beside it
    (`ReplyBudget.sent_adds`), adds what `gates.handled` and `_success_response` add from
    the request: the `include_per_item` entry of a read the request counted, for an op
    whose answer carries it (`content.PER_ITEM_ENTRY`), as the gate bound the call, the
    audience echoed and the keys the op does not read."""
    from types import SimpleNamespace

    from server.auth import reach
    from server.core import per_item_scope
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    op = OPERATIONS_BY_NAME[name]
    arguments = {"query": "q", "not_an_argument": 1}
    call = SimpleNamespace(op=op, arguments=arguments, listing=lambda: None, source=None)
    audience = reach.Reach(org="acme", audience=reach.parse_audience("group:g"))
    gates.per_item(op, None, SimpleNamespace(include_per_item=False), transport="mcp")
    try:
        with reach.bound(audience):
            per_item_scope.note_left_out(["copy-1"])
            entry = per_item_scope.applied_entry()
            added = mcp_outcome.reply_adds(call)({"found": True})
    finally:
        per_item_scope.clear()
    assert entry is not None
    assert added.get("applied") == ([entry.model_dump(mode="json")] if answers else None)
    assert added["audience"] == "group:g"
    assert "not_an_argument" in added["ignored_args"]


def _searched_memory() -> Coverage:
    """The coverage of a search whose one leg, memory, was searched and found nothing."""
    legs = [LegCoverage(leg="memory", state="searched", hits=0)]
    return finish_coverage(
        Coverage(complete=True, legs=legs, summary=""), empty=True, view="summary"
    )


def test_lean_adds_no_coverage_to_an_answer_without_one() -> None:
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import coverage_field, keep_coverage

    today = MemoryGetOutput(found=True, value="v").model_dump(mode="json")
    assert "coverage" not in keep_coverage(MemoryGetOutput, today, lean_result(today, {}))
    # Every search answer carries one, which passes through whole.
    assert coverage_field(SearchOutput) == "coverage"
    present = SearchOutput(coverage=_searched_memory()).model_dump(mode="json")
    assert lean_search_result(present, {})["coverage"] == present["coverage"]


def test_tool_text_starts_with_the_coverage_sentence() -> None:
    """A reader of the text block alone sees what the answer covers first; an answer
    with no coverage block is its JSON, as before."""
    from server.memory.api.models_crud import MemoryGetOutput
    from server.transport.lean_results import tool_text

    full = _past_answer()
    text = tool_text(MemoryGetOutput, full)
    summary, _, body = text.partition("\n")
    assert summary == full["coverage"]["summary"] and summary
    assert json.loads(body) == full
    today = {"found": True, "value": "v"}
    assert tool_text(MemoryGetOutput, today) == json_literal(today)


def test_tool_text_writes_non_ascii_text_as_itself() -> None:
    """Fails when the text block writes a non-ASCII character as a `\\uXXXX` escape (six
    characters for one, twelve past U+FFFF), when a character that renders as nothing or
    breaks a line (U+007F, U+0085, U+2028) reaches the model raw, or when a value JSON has
    no type for stops the answer."""
    from server.transport.lean_results import tool_text

    assert tool_text(None, {"value": "デプロイ"}) == '{"value": "デプロイ"}'
    hidden = {"value": "a\u202eb\U000e0041c\u2028d\x7fe\x85f"}
    assert tool_text(None, hidden) == (
        '{"value": "a\\u202eb\\udb40\\udc41c\\u2028d\\u007fe\\u0085f"}'
    )
    at = datetime(2030, 3, 1, tzinfo=UTC)
    assert tool_text(None, {"at": at}) == '{"at": "2030-03-01 00:00:00+00:00"}'


def test_a_memory_get_answer_over_mcp_writes_its_value_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the text block of a `tools/call` answer escapes the non-ASCII text that
    `structuredContent` carries as itself, or no longer parses to it."""
    from server.memory.api.models_crud import MemoryGetOutput

    value = "デプロイは火曜と木曜のみ"
    arguments = {
        "org": "acme",
        "namespace": "acme",
        "agent": "deployer",
        "memory_key": "deploy_window",
    }
    result = MemoryGetOutput(found=True, memory_key="deploy_window", value=value)
    answer = _served(monkeypatch, "memory.get", arguments, result)
    text = answer["content"][0]["text"]
    assert value in text and "\\u" not in text
    assert answer["structuredContent"]["value"] == value
    assert json.loads(text) == answer["structuredContent"]


def test_a_loom_op_answer_writes_non_ascii_text_as_itself() -> None:
    """Fails when the text block of a `loom_op` answer or refusal escapes non-ASCII text."""
    from server.transport.mcp_op import _result

    refused = {"error": "no op 'mémoire.get' reachable here", "code": "UNKNOWN_OP"}
    for out, said in (
        (_result(1, {"value": "デプロイ"}), "デプロイ"),
        (_result(1, refused, error=True), "mémoire.get"),
    ):
        text = out["result"]["content"][0]["text"]
        assert said in text and "\\u" not in text
        assert json.loads(text) == out["result"]["structuredContent"]


def test_lean_keeps_item_times_on_list_entries() -> None:
    """The lean result of a list at another time keeps, on each entry, what says which
    version it is and what happened to the key since, and keeps the coverage whole."""
    from datetime import UTC, datetime

    from server.memory.api.models_crud import MemoryListOutput, _MemoryListEntry
    from server.transport.lean_results import coverage_field, keep_coverage, tool_text

    at = datetime(2030, 3, 1, tzinfo=UTC)
    entry = _MemoryListEntry(
        memory_key="k",
        memory_type="semantic",
        confidence=1.0,
        version=1_900_000_000_000_000_000,
        created_at=at,
        value="the text of then",
        verdict="value",
        recorded_at=at,
        superseded_at=at,
        since="deleted",
    )
    coverage = _past_answer()["coverage"]
    full = MemoryListOutput(
        entries=[entry], truncated=True, coverage=coverage, next_cursor="next"
    ).model_dump(mode="json")
    assert coverage_field(MemoryListOutput) == "coverage"
    leaned = keep_coverage(MemoryListOutput, full, lean_result(full, {}))
    assert leaned["coverage"] == full["coverage"] and leaned["next_cursor"] == "next"
    for name in ("verdict", "version", "recorded_at", "since", "superseded_at", "value"):
        assert leaned["entries"][0][name] == full["entries"][0][name], name
    assert tool_text(MemoryListOutput, full).startswith(full["coverage"]["summary"])
    today = MemoryListOutput(entries=[entry.model_copy(update={"verdict": None})], truncated=False)
    dumped = today.model_dump(mode="json")
    assert "coverage" not in dumped and "next_cursor" not in dumped
    assert not {"verdict", "since", "actor", "valid_to"} & set(dumped["entries"][0])


def _past_search() -> dict:
    """A `search.query` answer for another time: one hit matched by its words, one whose
    text a later deletion withholds, and the coverage block."""
    from server.core.past_time import Instants, build_coverage, kind_coverage
    from server.memory.api.models_search import _MemorySearchHit

    def hit(key: str, **fields: object) -> _MemorySearchHit:
        base: dict = {
            "memory_key": key,
            "memory_type": "semantic",
            "content_excerpt": "the text of then",
            "distance": 1.0,
            "similarity": 0.0,
            "status": "active",
            "source_class": "asserted",
            "version": 1_900_000_000_000_000_000,
            "matched_on": "words",
            "recorded_at": "2030-03-01T00:00:00Z",
            "since": "changed",
            "superseded_at": "2030-04-01T00:00:00+00:00",
        }
        return _MemorySearchHit(**{**base, **fields})

    coverage = build_coverage(
        Instants(clock="record", record_ns=1_900_000_000_000_000_000),
        namespace="team",
        kinds=[kind_coverage("memory"), kind_coverage("shared")],
        gaps=[],
        searched=True,
        todays=["ranking", "vectors", "access"],
        retention_days=None,
    )
    hits = [hit("plan"), hit("secret", content_excerpt="", withheld="refused")]
    return SearchOutput(
        memory={"results": [h.model_dump(mode="json") for h in hits]},
        coverage=coverage,
    ).model_dump(mode="json")


def test_lean_search_keeps_past_time_fields() -> None:
    """On an answer that has `coverage` a memory hit keeps the version served, when it
    was recorded, what happened to the key since, how its similarity was measured and why
    it has no text; the block passes through whole. A hit that lost `version` or
    `withheld` reads as today's row."""
    full = _past_search()
    out = lean_search_result(copy.deepcopy(full), {"query": "plan"}, "team")
    assert out["coverage"] == full["coverage"] and out["coverage"]["gaps"] == []
    plan, secret = out["memory"]["results"]
    assert plan["version"] == 1_900_000_000_000_000_000
    assert (plan["matched_on"], plan["since"]) == ("words", "changed")
    assert plan["recorded_at"] and plan["superseded_at"] and plan["withheld"] is None
    assert (secret["withheld"], secret.get("content_excerpt", "")) == ("refused", "")
    for gone in ("similarity", "status", "source_class"):
        assert gone not in plan, gone
    explained = lean_search_result(
        copy.deepcopy(full), {"query": "plan", "explain": True}, "team", lambda _h: "why"
    )
    assert explained["coverage"] == full["coverage"]
    assert explained["memory"]["results"][0]["version"] == 1_900_000_000_000_000_000


def test_search_text_starts_with_coverage_sentence() -> None:
    """The text of a `loom_search` result for another time starts with the coverage
    sentence, which names the namespace and that only it was searched; with no time
    field it starts with the sentence of the legs searched, then the count line."""
    full = _past_search()
    answer = mcp_tools.search_answer(copy.deepcopy(full), {"query": "plan"}, "team")
    text = answer["content"][0]["text"]
    summary = full["coverage"]["summary"]
    assert text.startswith(summary) and "namespace team" in summary
    assert "Only this namespace was searched." in summary
    assert answer["structuredContent"]["coverage"] == full["coverage"]
    today = SearchOutput(coverage=_searched_memory()).model_dump(mode="json")
    answer = mcp_tools.search_answer(today, {"query": "plan"}, "team")
    first, second = answer["content"][0]["text"].splitlines()[:2]
    assert first == "Searched memory. An empty result is not evidence of absence."
    assert second.startswith("loom_search 'plan':")


def test_a_time_field_with_no_scope_named_searches_one_namespace_over_mcp() -> None:
    """Over MCP an unset scope is the fan-out; beside a time field it is the addressed
    namespace, and a scope the caller named is kept for the op to refuse."""
    from server.transport.mcp_defaults import coerce_search_arguments

    for fields, scope in (
        ({}, "all_mine"),
        ({"known_as_of": "2030-01-01T00:00:00Z"}, "this"),
        ({"as_of": "2030-01-01"}, "this"),
        ({"as_of": "2030-01-01", "namespace_scope": "all_mine"}, "all_mine"),
        ({"known_as_of": None}, "all_mine"),
    ):
        arguments = {"query": "q", **fields}
        coerce_search_arguments(arguments)
        assert arguments["namespace_scope"] == scope, fields


def test_a_top_k_past_the_setting_is_clamped_over_mcp_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over MCP a `top_k` past `search_top_k_max` reads the setting and one below 1 reads
    1, each returned as the reply's `applied` entry, and a `top_k` inside the bounds is
    kept with none: fails when the cap is a fixed number, or a clamp goes unnamed."""
    from server.core import request_work
    from server.core.read_envelope import Applied
    from server.settings import settings
    from server.transport import mcp_call
    from server.transport.mcp_defaults import coerce_search_arguments

    monkeypatch.setattr(settings, "search_top_k_max", 250)
    arguments: dict[str, Any] = {"query": "q", "top_k": 400}
    capped = coerce_search_arguments(arguments)
    assert arguments["top_k"] == 250
    assert capped == [Applied(field="top_k", requested=400, served=250, setting="search_top_k_max")]
    arguments = {"query": "q", "top_k": 0}
    assert coerce_search_arguments(arguments) == [Applied(field="top_k", requested=0, served=1)]
    assert arguments["top_k"] == 1
    arguments = {"query": "q", "top_k": 200}
    assert coerce_search_arguments(arguments) == [] and arguments["top_k"] == 200

    # The clamp noted for the call is named first in the reply's `applied`.
    held = Applied(field="order", requested="recent", served="relevance", reason="no_query")
    result = SimpleNamespace(applied=[held])
    with request_work.bind(request_work.RequestWork()):
        request_work.note_argument_clamp(capped[0])
        mcp_call._with_argument_clamps(result)
    assert result.applied == [capped[0], held]


@pytest.mark.parametrize("sent", [{}, {"bodies": None}, {"bodies": ""}, {"bodies": "bogus"}])
def test_an_unset_or_unknown_bodies_is_left_unset_over_mcp(sent: dict[str, Any]) -> None:
    """Over MCP an unset or unknown `bodies` sends none, so each section serves its stored
    unit: fails when MCP pins a body tier of its own."""
    from server.transport.mcp_defaults import coerce_search_arguments

    arguments = {"query": "q", **sent}
    coerce_search_arguments(arguments)
    assert "bodies" not in arguments


@pytest.mark.parametrize("bodies", ["full", "excerpt", "none", "unit"])
def test_a_named_bodies_is_kept_over_mcp(bodies: str) -> None:
    from server.transport.mcp_defaults import coerce_search_arguments

    arguments = {"query": "q", "bodies": bodies}
    coerce_search_arguments(arguments)
    assert arguments["bodies"] == bodies


@pytest.mark.parametrize(
    ("sent", "served", "named"),
    [
        (50, 200, True),
        (8000, 8000, False),
        ("8000", 8000, False),
        (8000.0, 8000, False),
        (99_999, 32_000, True),
        (99_999.0, 32_000, True),
        ("x", None, False),
        (-5, None, False),
        (8000.5, None, False),
    ],
)
def test_a_body_budget_is_clamped_into_its_bounds_over_mcp(
    sent: Any, served: Any, named: bool
) -> None:
    """Over MCP a `body_budget_tokens` past its bounds reads the nearer bound, named as the
    reply's `applied` entry, a whole number sent as a float or a string reads as one, and
    one that is no whole number is dropped, where HTTP would refuse both; `top_k` still
    clamps."""
    from server.core.read_envelope import Applied
    from server.transport.mcp_defaults import coerce_search_arguments

    arguments: dict[str, Any] = {"query": "q", "body_budget_tokens": sent, "top_k": 500}
    clamps = coerce_search_arguments(arguments)
    assert arguments.get("body_budget_tokens") == served
    assert arguments["top_k"] == 100
    clamp = [Applied(field="body_budget_tokens", requested=sent, served=served)]
    assert [c for c in clamps if c.field == "body_budget_tokens"] == (clamp if named else [])


def test_stage_kept_only_when_undecided() -> None:
    decided = {"memory_key": "a", "said_by": "user", "stage": "decided", "value": "x"}
    undecided = {"memory_key": "b", "said_by": "assistant", "stage": "undecided", "value": "y"}
    assert lean(decided) == {"memory_key": "a", "value": "x"}
    assert lean(undecided) == undecided
    # a payload with `stage` and no `said_by` is some other object's stage
    other = {"name": "build", "stage": "decided"}
    assert lean(other) == other


def test_a_projected_list_entry_sends_no_stage_for_a_decided_row() -> None:
    """Fails when a memory.list entry projected by `fields` keeps the `stage` of a decided
    row on MCP: the entry carries `said_by` beside it, unnamed, so both are dropped."""
    from server.memory.api.models_crud import MemoryListOutput, _MemoryListEntry

    entry = _MemoryListEntry(
        memory_key="ci_cache",
        memory_type="preference",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=["source:claude-code", "source_role:user"],
        value="Pin exact versions",
    )
    entry._projection = read_projection.resolve(
        _MemoryListEntry, ["value"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    payload = MemoryListOutput(entries=[entry], truncated=False).model_dump(mode="json")
    assert payload["entries"][0]["stage"] == "decided"
    assert lean(payload)["entries"] == [{"memory_key": "ci_cache", "value": "Pin exact versions"}]


@pytest.mark.parametrize("state", ["fresh", "moved", "changed", "unresolved", "missing"])
def test_lean_keeps_a_list_entrys_code_state(state: str) -> None:
    """The state says whether to check the code before acting on the memory, `fresh` too:
    a memory with no linked code carries none."""
    from server.memory.api.models_crud import MemoryListOutput, _MemoryListEntry

    code = {"code_state": state, "changed_since": "c0ffee" if state == "changed" else ""}
    linked, plain = (
        _MemoryListEntry(
            memory_key=key,
            memory_type="semantic",
            confidence=1.0,
            version=1,
            created_at=datetime(2026, 9, 1),
            value="`fetch_rows` returns three",
            **fields,
        )
        for key, fields in (("linked", code), ("plain", {}))
    )
    payload = MemoryListOutput(entries=[linked, plain], truncated=False).model_dump(mode="json")
    first, second = lean(payload)["entries"]
    assert {k: first[k] for k in code if k in first} == {k: v for k, v in code.items() if v}
    assert not code.keys() & second.keys()


def test_an_assistant_worklist_result_is_cut_to_the_tool_result_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assistant connection's `namespace.worklist` result is over the bound
    `Tools._request` refuses a result over, when its text and structured copies differ,
    when its kind is not marked truncated, when a kind it lists no row of carries its text,
    or when another connection's result is cut or loses a kind's text."""
    import contextvars

    from server.observability.assistant_call import set_assistant_call
    from server.settings import settings
    from tests.unit.test_native_assistant import _kinds_with_text, _widest_worklist_answer

    bound = settings.assistant_max_tool_result_chars
    arguments = {"org": "acme", "namespace": "team", "kinds": ["upstream_changed"], "limit": 5}

    def served(on_assistant: bool) -> dict[str, Any]:
        set_assistant_call(on_assistant)
        answer = _widest_worklist_answer("upstream_changed", 5)
        # a kind of five rows, all listed: only a cut marks it truncated
        answer["kinds"] = [
            {**k, "total": 5, "truncated": False} if k["kind"] == "upstream_changed" else k
            for k in answer["kinds"]
        ]
        return _served(monkeypatch, "namespace.worklist", arguments, answer)

    cut = contextvars.copy_context().run(served, True)
    structured = cut["structuredContent"]
    assert len(json.dumps(structured, ensure_ascii=False)) <= bound
    assert json.loads(cut["content"][0]["text"]) == structured
    assert 0 < len(structured["entries"]) < 5
    (row,) = (k for k in structured["kinds"] if k["kind"] == "upstream_changed")
    assert row["truncated"] is True
    assert _kinds_with_text(structured) == ["upstream_changed"]
    whole = contextvars.copy_context().run(served, False)["structuredContent"]
    assert len(whole["entries"]) == 5
    (row,) = (k for k in whole["kinds"] if k["kind"] == "upstream_changed")
    assert row["truncated"] is False
    assert _kinds_with_text(whole) == [k["kind"] for k in whole["kinds"]]


@pytest.mark.parametrize("more_kinds", [0, 10])
def test_an_assistant_worklist_result_that_lists_no_rows_fits_the_tool_result_bound(
    monkeypatch: pytest.MonkeyPatch, more_kinds: int
) -> None:
    """Fails when the `namespace.worklist` result an assistant connection returns for a call
    that names no kind, to a caller counted in every kind, is over the bound
    `Tools._request` refuses a result over, with this build's catalogue or one ten kinds
    longer, or when it leaves a kind out or carries a null count."""
    import contextvars
    from dataclasses import replace

    from server.memory.domain import worklist
    from server.observability.assistant_call import set_assistant_call
    from server.settings import settings
    from tests.unit.test_native_assistant import _widest_worklist_answer

    more = tuple(replace(worklist.KINDS[-1], kind=f"synthetic_{n}") for n in range(more_kinds))
    monkeypatch.setattr(worklist, "KINDS", worklist.KINDS + more)
    arguments = {"org": "acme", "namespace": "team", "kinds": [], "limit": 5}

    def served() -> dict[str, Any]:
        set_assistant_call(True)
        widest = _widest_worklist_answer(worklist.KINDS[0].kind, 5)
        answer = {**widest, "items": [], "entries": []}
        return _served(monkeypatch, "namespace.worklist", arguments, answer)

    structured = contextvars.copy_context().run(served)["structuredContent"]
    assert len(json.dumps(structured, ensure_ascii=False)) <= (
        settings.assistant_max_tool_result_chars
    )
    assert structured["items"] == [] and structured["entries"] == []
    assert [k["kind"] for k in structured["kinds"]] == [k.kind for k in worklist.KINDS]
    assert not [k["kind"] for k in structured["kinds"] if None in k.values()]


@pytest.mark.parametrize("op_name", ["memory.search", "knowledge.search"])
def test_an_expired_page_is_a_tool_error_that_names_the_search_again(
    monkeypatch: pytest.MonkeyPatch, op_name: str
) -> None:
    """Fails when a page that answers `page_expired` reaches an MCP client as an empty
    answer: a `memory.search` page and a `knowledge.search` page alike are an error whose
    text says to run the search again without `page`, with the code in its block."""
    from server.transport.mcp_outcome import PAGE_EXPIRED_TEXT

    page = "page/" + "a" * 20 + "@0"
    arguments = {"org": "acme", "namespace": "team", "query": "freeze", "page": page}
    answer = _served(
        monkeypatch, op_name, arguments, {"results": [], "abstain_code": "page_expired"}
    )
    assert answer["isError"] is True
    assert answer["content"] == [{"type": "text", "text": PAGE_EXPIRED_TEXT}]
    assert answer["structuredContent"]["abstain_code"] == "page_expired"


def test_a_catalogue_hit_read_by_its_address_drops_the_default_read() -> None:
    """Fails when a catalogue hit keeps `evidence`, or the `next` that reads the card at
    its own address where the reader was told a hit without `next` is read by its
    address; or drops that `next` elsewhere; or drops the home namespace with no `next`
    to name it. The text line names the card's address."""
    uri = "catalog://alice/chat"
    read = {"op": "knowledge.get", "arguments": {"source_uri": uri, "namespace": "alice"}}
    hit = {
        "type": "source",
        "name": "chat",
        "namespace": "alice",
        "kind": "slack",
        "state": "current",
        "source_uri": uri,
        "ref": "card:" + "a" * 24,
        "matched_by": ["meaning"],
        "evidence": "discovery",
        "next": read,
    }
    payload = {**copy.deepcopy(PAYLOAD), "catalog": {"results": [hit]}}
    by_address = lean_search_result(copy.deepcopy(payload), {}, "alice")["catalog"]["results"]
    assert by_address == [{k: v for k, v in hit.items() if k not in ("evidence", "next")}]
    kept = lean_search_result(copy.deepcopy(payload), {}, "alice", reads_by_address=False)
    [lean_hit] = kept["catalog"]["results"]
    assert lean_hit["next"] == read and "namespace" not in lean_hit
    assert mcp_tools._catalog_hit_line(hit).endswith(f"[source: alice/chat] (slack, current) {uri}")


def test_an_operation_hits_text_line_names_its_address_once() -> None:
    """Fails when an operation hit's text line repeats its namespace before its address,
    which already holds it, prints the address again, or ends with its live source's card
    address, which `live.query` does not run; or when the header leaves out how an
    operation is run while one is printed. A lean answer keeps the hit's `next`."""
    call = {
        "op": "live.query",
        "arguments": {"calls": [{"op": "alice/events/recent", "params": {"limit": 5}}]},
    }
    hit = {
        "type": "operation",
        "name": "alice/events/recent",
        "namespace": "alice",
        "kind": "query",
        "description": "Recent events.",
        "mode": "live",
        "state": "current",
        "source_uri": "catalog://alice/registration/events",
        "ref": "card:" + "b" * 24,
        "matched_by": ["meaning"],
        "probe_state": "ok",
        "evidence": "discovery",
        "next": call,
    }
    payload = {**copy.deepcopy(PAYLOAD), "catalog": {"results": [hit]}}
    [lean_hit] = lean_search_result(payload, {}, "alice")["catalog"]["results"]
    assert lean_hit["next"] == call
    assert mcp_tools._catalog_hit_line(lean_hit) == (
        "  - [operation: alice/events/recent] (query, live, current) Recent events."
    )
    header, line = mcp_tools._catalog_lines({"catalog": {"results": [lean_hit]}}, 5)
    assert mcp_tools.OPERATIONS_RUN in header and line.count("alice/events/recent") == 1


def test_a_catalogue_answer_with_no_operation_hit_says_nothing_of_operations() -> None:
    """Fails when the catalogue header says how an operation is run in an answer that
    prints no operation hit, one held past `top_k` included."""
    card = {
        "type": "source",
        "name": "chat",
        "namespace": "alice",
        "kind": "slack",
        "state": "current",
        "source_uri": "catalog://alice/chat",
    }
    operation = {**card, "type": "operation", "name": "alice/events/recent"}
    header, line = mcp_tools._catalog_lines({"catalog": {"results": [card, operation]}}, 1)
    assert header == "\n" + mcp_tools.CATALOG_HEADER.format(operations="")
    assert "operation" not in header and line.endswith("catalog://alice/chat")


def test_a_search_records_how_many_catalogue_hits_it_served() -> None:
    """Fails when the op ledger's `out_catalog_hits` is not the number of catalogue hits
    a `search.query` answer served, or is recorded for an answer with no catalogue
    section or for another op."""
    from server.observability.event_args import project_result

    served = {"memory": {"results": []}, "catalog": {"results": [{}, {}]}}
    assert project_result(served, op_name="search.query")["out_catalog_hits"] == "2"
    empty = {"catalog": {"results": []}}
    assert project_result(empty, op_name="search.query")["out_catalog_hits"] == "0"
    assert "out_catalog_hits" not in project_result({"memory": {}}, op_name="search.query")
    assert "out_catalog_hits" not in project_result(served, op_name="knowledge.search")


def _labelled_hit(n: int, label: str, *, machine: bool = False) -> dict[str, Any]:
    """A `knowledge.search` hit with its information-flow label, as the op answers it."""
    ifc = {"source_class": "asserted", "audience_label": label, "machine_authored": machine}
    return _document_hit(
        ref=f"doc:{n:024x}",
        source_uri=f"doc://{n}",
        content=f"Passage {n}: " + "the disk alert fired and the runbook says rotate logs. " * 4,
        source_class="asserted",
        audience_label=label,
        machine_authored=machine,
        _meta={"ifc": ifc},
    )


def _item(hit: dict[str, Any]) -> dict[str, Any]:
    """The result label's item for `hit`."""
    return {"ref": hit["ref"], "namespace": hit["namespace"], **hit["_meta"]["ifc"]}


def test_a_search_result_carries_the_label_of_every_served_item_in_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `loom_search` or by-name `knowledge.search` result leaves its labels in
    the model's text, loses one, reorders them or does not count the memory hits it
    serves with no label."""
    hits = [_labelled_hit(1, "internal", machine=True), _labelled_hit(2, "members")]
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    searched = {**copy.deepcopy(PAYLOAD), "knowledge": {"results": copy.deepcopy(hits)}}
    search = _served(monkeypatch, "search.query", arguments, searched)
    structured = search["structuredContent"]
    other = sum(
        len(v.get("results") or [])
        for k, v in structured.items()
        if k != "knowledge" and isinstance(v, dict)
    )
    assert len(structured["memory"]["results"]) > 0
    assert search["_meta"] == {
        "ifc": {
            "source_classes": ["asserted"],
            "audience_labels": ["internal", "members"],
            "machine_authored": True,
            "items": [_item(h) for h in hits],
            "unlabelled": other,
        }
    }
    assert "_meta" not in json.dumps(structured)
    assert all("_meta" not in block["text"] for block in search["content"])
    by_name = _served(
        monkeypatch, "knowledge.search", arguments, {"results": hits, "embedding_model": "m"}
    )
    assert by_name["_meta"]["ifc"]["items"] == [_item(h) for h in hits]
    assert by_name["_meta"]["ifc"]["unlabelled"] == 0
    assert "_meta" not in json.dumps(by_name["structuredContent"])


def test_a_search_lists_the_live_items_it_serves_after_its_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.search` result leaves out the hits of its `live` section,
    each the asker's own, counts one an older build served with no label as labelled, or
    states its documents' label where it would read as its live hits' too."""
    live_hit = {
        "id": "page-1",
        "title": "Rota",
        "url": "https://wiki.example.com/rota",
        "content": "The rota changes on Monday.",
        "source": {"namespace": "team", "name": "wiki"},
        "source_class": "external",
        "audience_label": "personal",
    }
    unlabelled = {k: v for k, v in live_hit.items() if k != "audience_label"}
    live = {"results": [live_hit, {**unlabelled, "id": "page-2"}], "sources": []}
    hits = [_labelled_hit(1, "internal"), _labelled_hit(2, "internal")]
    arguments = {"org": "acme", "namespace": "team", "query": "rota"}
    answer = {"results": copy.deepcopy(hits), "embedding_model": "m", "live": live}
    searched = _served(monkeypatch, "knowledge.search", arguments, copy.deepcopy(answer))
    assert "audience_label" not in searched["structuredContent"]
    assert len(searched["structuredContent"]["live"]["results"]) == 2
    personal = {
        "ref": live_hit["url"],
        "namespace": "",
        "source_class": "external",
        "audience_label": "personal",
        "machine_authored": False,
    }
    assert searched["_meta"]["ifc"]["items"] == [*map(_item, hits), personal]
    assert searched["_meta"]["ifc"]["unlabelled"] == 1
    only_live = _served(monkeypatch, "knowledge.search", arguments, {**answer, "results": []})
    assert only_live["_meta"]["ifc"]["items"] == [personal]


def test_a_hit_that_carries_no_label_is_listed_unknown() -> None:
    """A hit of an answer stored by a build that does not label documents has no `_meta`:
    the result label lists it `unknown`, never a default audience."""
    from server.transport import result_labels

    hit = _document_hit()
    unknown = {"source_class": "unknown", "audience_label": "unknown", "machine_authored": False}
    meta = result_labels.op_meta("knowledge.search", {"results": [hit]}, {"results": [hit]})
    assert meta == {
        "ifc": {
            "source_classes": ["unknown"],
            "audience_labels": ["unknown"],
            "machine_authored": False,
            "items": [{"ref": hit["ref"], "namespace": hit["namespace"], **unknown}],
            "unlabelled": 0,
        }
    }


def test_an_item_that_names_no_ref_or_address_is_listed_with_its_label() -> None:
    """Fails when a hit with no ref, or a fetched document with no address, fails the
    reply or loses its label: each served hit is read from the answer's hit at its place."""
    from server.transport import result_labels

    hit = {k: v for k, v in _labelled_hit(1, "internal").items() if k != "ref"}
    served = {k: v for k, v in hit.items() if k != "_meta"}
    meta = result_labels.op_meta("knowledge.search", {"results": [hit]}, {"results": [served]})
    assert meta is not None
    [item] = meta["ifc"]["items"]
    assert (item["ref"], item["namespace"], item["audience_label"]) == ("", "team", "internal")
    fetch = {"found": True, "namespace": "team", "_meta": hit["_meta"]}
    meta = result_labels.op_meta("knowledge.get", fetch, fetch)
    assert meta is not None and meta["ifc"]["items"][0]["ref"] == ""


def test_a_hit_the_reply_names_otherwise_than_the_answer_at_its_place_is_unlabelled() -> None:
    """Fails when a reply whose hits a step reordered or thinned in the middle lists a hit
    with the label of the answer's hit at its place, another hit's. A prefix of the
    answer's hits is listed with their own labels."""
    from server.transport.result_labels import search_meta

    full = {
        "memory": {
            "results": [
                {"memory_key": "a", "audience_label": "public"},
                {"memory_key": "b", "audience_label": "personal"},
            ]
        }
    }
    reordered = {"memory": {"results": [{"memory_key": "b"}, {"memory_key": "a"}]}}
    meta = search_meta(full, reordered)
    assert meta is not None
    assert (meta["ifc"]["items"], meta["ifc"]["unlabelled"]) == ([], 2)
    meta = search_meta(full, {"memory": {"results": [{"memory_key": "a"}]}})
    assert meta is not None
    assert [(i["ref"], i["audience_label"]) for i in meta["ifc"]["items"]] == [("a", "public")]


def test_a_fetch_result_carries_its_label(monkeypatch: pytest.MonkeyPatch) -> None:
    ifc = {
        "source_class": "unknown",
        "audience_label": "restricted:vault",
        "machine_authored": False,
    }
    fetch = {
        "found": True,
        "source_uri": "doc://a",
        "namespace": "team",
        "content": "Rotate the logs before the disk fills.",
        "source_class": "",
        "audience_label": "restricted:vault",
        "machine_authored": False,
        "_meta": {"ifc": ifc},
    }
    arguments = {"org": "acme", "namespace": "team", "source_uri": "doc://a"}
    label = {
        "source_classes": ["unknown"],
        "audience_labels": ["restricted:vault"],
        "machine_authored": False,
        "items": [{"ref": "doc://a", "namespace": "team", **ifc}],
        "unlabelled": 0,
    }
    got = _served(monkeypatch, "knowledge.get", arguments, copy.deepcopy(fetch))
    assert got["_meta"] == {"ifc": label}
    assert "_meta" not in got["structuredContent"]
    assert got["structuredContent"]["audience_label"] == "restricted:vault"
    missing = _served(monkeypatch, "knowledge.get", arguments, {"found": False, "source_uri": "x"})
    assert "_meta" not in missing


@pytest.mark.parametrize("assistant", [False, True])
def test_an_explained_result_keeps_every_label_field_but_each_items_meta(
    monkeypatch: pytest.MonkeyPatch, assistant: bool
) -> None:
    """Fails when an explained `loom_search`, `knowledge.search` or `knowledge.get` result,
    or one served to the assistant toolset, repeats an item's label in its `_meta` inside
    the model's text, or loses the result label, which is read from the answer itself."""
    monkeypatch.setattr(lean_results, "assistant_call", lambda: assistant)
    hits = [_labelled_hit(1, "members"), _labelled_hit(2, "members")]
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    if not assistant:
        arguments["explain"] = True
    answer = {"results": copy.deepcopy(hits), "embedding_model": "m"}
    searched = _served(monkeypatch, "knowledge.search", arguments, answer)
    full = {**copy.deepcopy(PAYLOAD), "knowledge": copy.deepcopy(answer)}
    sections = _served(monkeypatch, "search.query", arguments, full)
    for result, served in [
        (searched, searched["structuredContent"]["results"]),
        (sections, sections["structuredContent"]["knowledge"]["results"]),
    ]:
        assert [h["audience_label"] for h in served] == ["members", "members"]
        assert all(h["machine_authored"] is False and "_meta" not in h for h in served)
        assert result["_meta"]["ifc"]["items"] == [_item(h) for h in hits]
        assert all('"_meta"' not in block["text"] for block in result["content"])
    fetch = {**_labelled_hit(3, "internal"), "found": True}
    # A read of one document explains its facets: any `explain` keeps the full answer.
    read = {**arguments, "source_uri": "doc://3"} | ({} if assistant else {"explain": "facets"})
    got = _served(monkeypatch, "knowledge.get", read, fetch)
    assert "_meta" not in got["structuredContent"]
    assert got["structuredContent"]["audience_label"] == "internal"
    assert got["_meta"]["ifc"]["audience_labels"] == ["internal"]


def test_a_cut_reply_lists_only_the_items_it_serves_and_measures_no_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The result label is added after the fit: it lists the hits the cut kept, in their
    order, and a reply fitted with it is the reply fitted without it."""
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.transport import result_labels

    hits = [_labelled_hit(n, "internal" if n % 2 else "members") for n in range(1, 9)]
    arguments = {"org": "acme", "namespace": "team", "query": "disk"}
    with bind_budget(ReplyBudget(1_500, "call")):
        cut = _served(
            monkeypatch,
            "knowledge.search",
            arguments,
            {"results": copy.deepcopy(hits), "embedding_model": "m"},
        )
        monkeypatch.setattr(result_labels, "op_meta", lambda *a: None)
        unlabelled = _served(
            monkeypatch,
            "knowledge.search",
            arguments,
            {"results": copy.deepcopy(hits), "embedding_model": "m"},
        )
    served = cut["structuredContent"]["results"]
    assert 0 < len(served) < len(hits)
    assert [i["ref"] for i in cut["_meta"]["ifc"]["items"]] == [h["ref"] for h in served]
    assert unlabelled["structuredContent"] == cut["structuredContent"]
    assert unlabelled["content"] == cut["content"] and "_meta" not in unlabelled


def _sent_chars(output_model: Any, structured: Any) -> int:
    """What a reply of `structured` sends, as its budget counts it for a client that is
    sent the structured content unfenced: the longer of the text block and that content."""
    return max(len(lean_results.tool_text(output_model, structured)), reply_chars(structured))


# What the entity names of a `namespace.taxonomy` answer start with. The text block fences
# each name for every client. For a client that is sent the structured content unfenced,
# the text block is the longer block of ASCII names, and the structured content, which
# escapes them, the longer block of CJK names.
_ASCII_NAME = "export-queue-of-the-nightly-billing-region-"
_CJK_NAME = "夜間請求書出力待ち行列の地域"


def _sent_fenced_chars(reply: dict[str, Any]) -> int:
    """What `reply`, a `tools/call` result, sends a client that is sent the structured
    content fenced, as its budget counts it: the longer of the text block and that content
    fenced."""
    fenced, _ = prompt_fence.fence_untrusted(reply["structuredContent"], "0a1b2c3d")
    return max(len(reply["content"][0]["text"]), reply_chars(fenced))


def _taxonomy(stem: str, total: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """`total` entity names that start with `stem`, and the `namespace.taxonomy` answer
    that lists them."""
    names = [{"value": f"{stem}{i:04d}", "count": 3} for i in range(total)]
    return names, {"tags": [], "entities": names, "memory_count": total, "memory_types": []}


def _taxonomy_reply(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], *, fenced_structured: bool = False
) -> dict[str, Any]:
    """The `tools/call` result of a `namespace.taxonomy` call that answers `answer`, for a
    client that is sent the structured content fenced when `fenced_structured`."""
    arguments = {"org": "acme", "namespace": "team", "top_n_entities": 500}
    return _served(
        monkeypatch,
        "namespace.taxonomy",
        arguments,
        copy.deepcopy(answer),
        fenced_structured=fenced_structured,
    )


def _cut_taxonomy_reply(
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, Any],
    budget: int,
    *,
    fenced_structured: bool = False,
) -> tuple[dict[str, Any], list[int]]:
    """The `tools/call` result of a `namespace.taxonomy` call that answers `answer` under
    a reply budget of `budget` characters, and what each whole measure of its fit counted,
    in order."""
    from server.core.read_envelope import ReplyBudget, bind_budget

    measures: list[int] = []
    measure = mcp_outcome._SentText.measure

    def counted(sent: Any, payload: Any) -> int:
        measures.append(measure(sent, payload))
        return measures[-1]

    monkeypatch.setattr(mcp_outcome._SentText, "measure", counted)
    with bind_budget(ReplyBudget(budget, "call", fences_copied_text=True)):
        reply = _taxonomy_reply(monkeypatch, answer, fenced_structured=fenced_structured)
    return reply, measures


def _holding(served: dict[str, Any], names: list[dict[str, Any]], count: int) -> dict[str, Any]:
    """`served`, a cut `namespace.taxonomy` reply, as it holds the first `count` of
    `names`."""
    sent = copy.deepcopy(served)
    sent["entities"] = names[:count]
    sent["cut"]["dropped"] = len(names) - count
    sent["cut"]["next"]["arguments"]["arguments"]["reply_offset"] = count
    return sent


@pytest.mark.parametrize("total", [200, 400])
@pytest.mark.parametrize(
    ("stem", "text_longer"), [(_ASCII_NAME, True), (_CJK_NAME, False)], ids=["ascii", "cjk"]
)
def test_a_cut_list_of_fenced_names_measures_the_whole_reply_a_fixed_number_of_times(
    monkeypatch: pytest.MonkeyPatch, total: int, stem: str, text_longer: bool
) -> None:
    """The text block fences each entity name of a `namespace.taxonomy` answer for every
    client, also one that is sent the structured content unfenced. The fit counts each
    name as the longer block of such a reply sends it, so its first estimate is within a
    name or two of the names that fit, and the whole reply is measured the same few times
    whatever the count of names. Fails when a name is counted unfenced, as the structured
    content holds it: the estimate of ASCII names then keeps more names than fit. Fails
    when a name is counted fenced with its escapes, as neither block holds it: the cut of
    CJK names then keeps under nine in ten of the names that fit."""
    from server.operations.registry import OPERATIONS_BY_NAME

    model = OPERATIONS_BY_NAME["namespace.taxonomy"].output_model
    names, answer = _taxonomy(stem, total)
    whole = _taxonomy_reply(monkeypatch, answer)
    text = whole["content"][0]["text"]
    assert text.count("<<data value ") == total
    assert (len(text) > reply_chars(whole["structuredContent"])) is text_longer
    budget = _sent_chars(model, whole["structuredContent"]) // 2
    cut, measures = _cut_taxonomy_reply(monkeypatch, answer, budget)
    served = cut["structuredContent"]
    kept = len(served["entities"])
    assert served == _holding(served, names, kept)
    assert measures[-1] == _sent_chars(model, served) <= budget
    # The uncut reply, the reply of no name, and the cut with a step back or two for the
    # line on the markers, which the reply of no name does not hold.
    assert len(measures) <= 5
    # The names a search that adds one name at a time keeps.
    most = kept
    while _sent_chars(model, _holding(served, names, most + 1)) <= budget:
        most += 1
    assert total // 3 < kept and kept >= 0.9 * most


@pytest.mark.parametrize("stem", [_ASCII_NAME, _CJK_NAME * 3], ids=["ascii", "cjk"])
def test_a_budget_of_the_reply_that_holds_one_fenced_name_serves_that_name(
    monkeypatch: pytest.MonkeyPatch, stem: str
) -> None:
    """A cut `namespace.taxonomy` reply that holds its first entity name alone is served
    under a budget of what it sends and refused under one character less, for a client
    that is sent the structured content unfenced, whichever block holds the name longer:
    the measured reply decides, not the count of the name. Fails when a count that passes
    what the reply sends of the name refuses a reply that fits."""
    from server.core.errors import ReplyBudgetTooSmallError
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.operations.registry import OPERATIONS_BY_NAME

    model = OPERATIONS_BY_NAME["namespace.taxonomy"].output_model
    names, answer = _taxonomy(stem, 6)

    def served(budget: int) -> dict[str, Any]:
        with bind_budget(ReplyBudget(budget, "call", fences_copied_text=True)):
            return _taxonomy_reply(monkeypatch, answer)["structuredContent"]

    whole = _taxonomy_reply(monkeypatch, answer)
    some = served(_sent_chars(model, whole["structuredContent"]) - 1)
    assert 1 <= len(some["entities"]) < 6
    one = _holding(some, names, 1)
    budget = _sent_chars(model, one)
    assert served(budget) == one
    with pytest.raises(ReplyBudgetTooSmallError):
        served(budget - 1)


def test_a_first_name_that_fits_is_served_beside_a_list_the_other_block_holds_longer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a client that is sent the structured content unfenced, tags of CJK text make
    that content the longer block of a `namespace.taxonomy` reply, and its entity names of
    ASCII text are longer in the text block. The count of the first name beside the reply
    of no name then passes what the reply of that name sends, so the measured reply
    decides: it is served under a budget of what it sends and refused under one character
    less, for the budget that serves it. Fails when the count alone refuses the reply of a
    first name that fits, and when the refusal names the count."""
    from server.core.errors import ReplyBudgetTooSmallError
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.reply_budget import MIN_MARGIN_CHARS

    model = OPERATIONS_BY_NAME["namespace.taxonomy"].output_model
    names, answer = _taxonomy(_ASCII_NAME, 200)
    answer["tags"] = [{"value": f"{_CJK_NAME * 3}{i:04d}", "count": 3} for i in range(30)]

    def served(budget: int) -> dict[str, Any]:
        with bind_budget(ReplyBudget(budget, "call", fences_copied_text=True)):
            return _taxonomy_reply(monkeypatch, answer)["structuredContent"]

    whole = _taxonomy_reply(monkeypatch, answer)
    some = served(_sent_chars(model, whole["structuredContent"]) // 2)
    assert 1 <= len(some["entities"]) < 200 and some["tags"] == answer["tags"]
    one = _holding(some, names, 1)
    assert len(lean_results.tool_text(model, one)) < reply_chars(one)
    budget = _sent_chars(model, one)
    assert served(budget) == one
    with pytest.raises(ReplyBudgetTooSmallError) as refused:
        served(budget - 1)
    assert refused.value.extra["min_reply_chars"] == budget + MIN_MARGIN_CHARS


def test_a_cut_list_that_mixes_names_each_block_holds_longer_keeps_most_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each name counts as the longer block holds it, so a list that mixes ASCII names,
    longer in the text block, with CJK names, longer in the structured content, is counted
    over what either block sends of it. For a client that is sent the structured content
    unfenced its cut can then hold fewer names than fit, and holds at least 17 in 20 of
    them, and the whole reply is still measured a few times."""
    from server.operations.registry import OPERATIONS_BY_NAME

    model = OPERATIONS_BY_NAME["namespace.taxonomy"].output_model
    names = [
        {"value": f"{_CJK_NAME if i % 2 else _ASCII_NAME}{i:04d}", "count": 3} for i in range(400)
    ]
    answer = {"tags": [], "entities": names, "memory_count": 400, "memory_types": []}
    whole = _taxonomy_reply(monkeypatch, answer)
    budget = _sent_chars(model, whole["structuredContent"]) // 2
    cut, measures = _cut_taxonomy_reply(monkeypatch, answer, budget)
    served = cut["structuredContent"]
    kept = len(served["entities"])
    assert served == _holding(served, names, kept)
    assert _sent_chars(model, served) <= budget
    assert len(measures) <= 5
    most = kept
    while _sent_chars(model, _holding(served, names, most + 1)) <= budget:
        most += 1
    assert kept >= 0.85 * most


def test_a_cut_list_sent_fenced_in_both_blocks_is_counted_as_both_hold_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that is sent the structured content fenced gets each entity name of a
    `namespace.taxonomy` answer fenced in both blocks, and the fit counts the name as they
    hold it: its first estimate is within a name or two of the names that fit, and the
    whole reply is measured a few times. Fails when the name is counted unfenced as well,
    as no block of this reply holds it: the estimate of CJK names then keeps about a third
    more names than fit, and the fit steps back for them."""
    _, answer = _taxonomy(_CJK_NAME, 200)
    whole = _taxonomy_reply(monkeypatch, answer, fenced_structured=True)
    budget = _sent_fenced_chars(whole) // 2
    cut, measures = _cut_taxonomy_reply(monkeypatch, answer, budget, fenced_structured=True)
    served = cut["structuredContent"]
    kept = len(served["entities"])
    assert 200 // 3 < kept < 200 and served["cut"]["dropped"] == 200 - kept
    assert _sent_fenced_chars(cut) <= budget
    # The uncut reply, the reply of no name, and the cut with a step back or two for the
    # line on the markers, which the reply of no name does not hold.
    assert len(measures) <= 5


@pytest.mark.parametrize("shape", [{"format": "table"}, {"fields": ["content"]}])
def test_a_shaped_search_result_lists_every_hit_it_serves(
    monkeypatch: pytest.MonkeyPatch, shape: dict[str, Any]
) -> None:
    """Fails when a reply that `format` renders as a table or `fields` projects lists
    fewer items in its result label than it serves: the label reads the kept hits whole,
    before the reply is shaped."""
    hits = [_labelled_hit(1, "internal"), _labelled_hit(2, "members", machine=True)]
    arguments = {"org": "acme", "namespace": "team", "query": "disk", **shape}
    answer = {"results": copy.deepcopy(hits), "embedding_model": "m"}
    searched = _served(monkeypatch, "knowledge.search", arguments, answer)
    assert searched["_meta"]["ifc"]["items"] == [_item(h) for h in hits]
    assert searched["_meta"]["ifc"]["machine_authored"] is True


def test_a_lean_fetch_drops_its_false_flag_but_not_a_continuations_read_option() -> None:
    """Fails when the lean shape leaves a fetch's `machine_authored: false` in, or drops
    the `machine_authored` a continuation's arguments send, which reads the next page as
    the first one was read."""
    from server.transport.lean_results import mcp_op_result

    after = {"source_uri": "doc://a", "namespace": "team", "machine_authored": "exclude"}
    fetch = {
        "found": True,
        "source_uri": "doc://a",
        "namespace": "team",
        "content": "Rotate the logs before the disk fills.",
        "audience_label": "members",
        "machine_authored": False,
        "cut": {"next": {"op": "knowledge.get", "arguments": after}},
    }
    arguments = {"org": "acme", "namespace": "team", "source_uri": "doc://a"}
    lean_fetch = mcp_op_result("knowledge.get", copy.deepcopy(fetch), arguments, None)
    assert "machine_authored" not in lean_fetch and "audience_label" not in lean_fetch
    assert lean_fetch["cut"]["next"]["arguments"]["machine_authored"] == "exclude"


def test_a_read_of_several_documents_lists_each_item_it_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `loom_fetch` of several documents leaves a found item out of its result
    label, lists a missing or deferred one, which serves no document, keeps an item's
    `_meta` in the model's text, or labels a read that found none."""
    found = {**_labelled_hit(1, "internal", machine=True), "found": True, "deferred": False}
    other = {**_labelled_hit(2, "members"), "found": True, "deferred": False}
    missing = {"found": False, "source_uri": "doc://gone", "namespace": "team"}
    deferred = {"source_uri": "doc://later", "namespace": "team", "deferred": True}
    items = [found, missing, other, deferred]
    several = {"found": True, "source_uri": "", "items": items, "truncated": True}
    arguments = {"org": "acme", "namespace": "team", "items": [{"source_uri": "doc://1"}]}
    got = _served(monkeypatch, "knowledge.get", arguments, copy.deepcopy(several))
    listed = [{**_item(h), "ref": h["source_uri"]} for h in (found, other)]
    assert got["_meta"]["ifc"]["items"] == listed
    assert got["_meta"]["ifc"]["unlabelled"] == 0
    assert got["_meta"]["ifc"]["machine_authored"] is True
    assert "_meta" not in json.dumps(got["structuredContent"])
    none_found = {**several, "found": False, "items": [missing, deferred]}
    assert "_meta" not in _served(monkeypatch, "knowledge.get", arguments, none_found)


def test_the_result_label_counts_every_unlabelled_item_the_reply_serves() -> None:
    """Fails when `unlabelled` leaves out the caller's private notes of the memory section
    or the rows of live sources' operations, which carry no label either."""
    from server.transport import result_labels

    hit = _labelled_hit(1, "internal")
    served = {
        "memory": {"results": [{"memory_key": "a"}], "private_results": [{"memory_key": "b"}]},
        "knowledge": {"results": [hit]},
        "live": {"results": [{"id": "page-1"}], "op_results": [{"id": "r1"}, {"id": "r2"}]},
        "applied": [{"field": "top_k"}],
    }
    meta = result_labels.search_meta(served, served)
    assert meta is not None and meta["ifc"]["unlabelled"] == 5
    answer = {"results": [hit], "live": served["live"]}
    by_name = result_labels.op_meta("knowledge.search", answer, answer)
    assert by_name is not None and by_name["ifc"]["unlabelled"] == 3


def test_facet_counts_keyed_under_a_list_name_serve_no_item() -> None:
    """Fails when a search's facet counts, which a facet field named like a list of hits
    (`results`, `op_results`) keys under that name, are read as a section: the result's
    `_meta` raises on the counts, or lists their figures as unlabelled items."""
    from server.transport.result_labels import search_meta

    hit = _labelled_hit(1, "internal")
    counts = {"values": [{"value": "eu", "count": 2}], "other_count": 0, "distinct_values": 1}
    served = {
        "knowledge": {"results": [hit]},
        "facet_counts": {"results": counts, "op_results": counts},
    }
    meta = search_meta(served, served)
    assert meta is not None
    assert [i["ref"] for i in meta["ifc"]["items"]] == [hit["ref"]]
    assert meta["ifc"]["unlabelled"] == 0


def test_every_search_section_states_a_shared_label_once_and_meta_lists_each_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a section other than knowledge repeats a label every hit shares, drops a
    label an audience gave (`group:eng`) or states one some hit does not carry, or when the
    result's `_meta.ifc` leaves out or counts unlabelled an item the reply serves."""
    searched = copy.deepcopy(PAYLOAD)
    for h in searched["memory"]["results"]:
        h["audience_label"] = "group:eng"
    turns = searched["conversations"]["results"]
    turns.append({**turns[0], "ref": "session:4ab6#4"})
    for h in turns:
        h["audience_label"] = "internal"
    searched["knowledge"] = {
        "results": [_labelled_hit(1, "group:eng"), _labelled_hit(2, "members")]
    }
    role = {"label": "role", "value": "lead", "namespace": "notes", "audience_label": "members"}
    searched["profile"] = {"results": [role]}
    card = {"type": "source", "name": "wiki", "namespace": "notes", "kind": "crawl"}
    searched["catalog"] = {
        "results": [
            {**card, "ref": f"card:{name}", "name": name, "audience_label": "group:eng"}
            for name in ("wiki", "chat")
        ]
    }
    arguments = {"org": "acme", "namespace": "team", "query": "where"}
    search = _served(monkeypatch, "search.query", arguments, searched)
    structured = search["structuredContent"]
    assert structured["catalog"]["audience_label"] == "group:eng"
    assert all("audience_label" not in h for h in structured["catalog"]["results"])
    assert structured["memory"]["audience_label"] == "group:eng"
    assert all("audience_label" not in h for h in structured["memory"]["results"])
    assert structured["conversations"]["audience_label"] == "internal"
    assert all("audience_label" not in h for h in structured["conversations"]["results"])
    knowledge = structured["knowledge"]
    assert [h.get("audience_label") for h in knowledge["results"]] == ["group:eng", None]
    assert "audience_label" not in knowledge  # mixed: each hit keeps its own
    assert "audience_label" not in structured["profile"]  # one `members` hit: unsaid
    assert "audience_label" not in structured["profile"]["results"][0]
    ifc = search["_meta"]["ifc"]
    assert ifc["unlabelled"] == 0
    assert ifc["audience_labels"] == ["group:eng", "internal", "members"]
    ref_of = {
        "memory": "memory_key",
        "knowledge": "ref",
        "conversations": "ref",
        "profile": "label",
        "catalog": "ref",
    }
    assert [i["ref"] for i in ifc["items"]] == [
        h[ref_of[name]] for name in structured if name in ref_of for h in searched[name]["results"]
    ]
    assert {i["source_class"] for i in ifc["items"]} == {"asserted", "unknown"}


def test_a_memory_search_result_states_its_shared_label_once_and_lists_each_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hit(key: str, **fields: Any) -> dict[str, Any]:
        return {"memory_key": key, "content_excerpt": "text", "rank_score": 0.9, **fields}

    answer = {
        "results": [hit("a", audience_label="group:eng"), hit("b", audience_label="group:eng")],
        "taken_up_results": [hit("c", namespace="other", audience_label="group:eng")],
        "embedding_model": "m",
    }
    arguments = {"org": "acme", "namespace": "team", "query": "where"}
    got = _served(monkeypatch, "memory.search", arguments, copy.deepcopy(answer))
    structured = got["structuredContent"]
    assert structured["audience_label"] == "group:eng"
    assert all("audience_label" not in h for h in structured["results"])
    assert all("audience_label" not in h for h in structured["taken_up_results"])
    ifc = got["_meta"]["ifc"]
    # A hit of the addressed namespace names none, as the answer serves it.
    assert [(i["ref"], i["namespace"]) for i in ifc["items"]] == [
        ("a", ""),
        ("b", ""),
        ("c", "other"),
    ]
    assert (ifc["audience_labels"], ifc["unlabelled"]) == (["group:eng"], 0)
    # From a server that labels no memory hit, every hit is counted unlabelled.
    for h in [*answer["results"], *answer["taken_up_results"]]:
        del h["audience_label"]
    older = _served(monkeypatch, "memory.search", arguments, answer)
    assert older["_meta"]["ifc"]["items"] == [] and older["_meta"]["ifc"]["unlabelled"] == 3


def test_an_issue_with_no_link_is_named_by_its_namespace_and_number() -> None:
    """Fails when a duplicate check's nearest issue, which the lean section keeps without
    its link, is listed in `_meta.ifc.items` with an empty ref no client can tie to it, or
    when an issue that names no namespace is given the one the search addressed, which
    the tracker leg never reads."""
    from server.transport.result_labels import search_meta

    tracker = {
        "results": [{"number": 4, "url": "https://x/4", "audience_label": "public"}],
        "nearest": [
            {"namespace": "issues", "number": 12, "audience_label": "public"},
            {"number": 13, "audience_label": "unknown"},
        ],
    }
    meta = search_meta({"tracker": tracker}, {"tracker": tracker})
    assert meta is not None
    assert [(i["ref"], i["namespace"]) for i in meta["ifc"]["items"]] == [
        ("https://x/4", ""),
        ("issues#12", "issues"),
        ("#13", ""),
    ]


def test_a_turn_or_memory_an_agent_said_is_machine_authored() -> None:
    """Fails when a reply that serves an agent's own words, a turn the assistant said or a
    memory drawn from one, reads `machine_authored: false`."""
    from server.transport.result_labels import op_meta, search_meta

    def turn(n: int, said: str) -> dict[str, Any]:
        return {"ref": f"session:9c01#{n}", "said": said, "audience_label": "personal"}

    conversations = {"results": [turn(1, "user"), turn(2, "assistant")]}
    meta = search_meta({"conversations": conversations}, {"conversations": conversations})
    assert meta is not None
    assert [i["machine_authored"] for i in meta["ifc"]["items"]] == [False, True]
    assert meta["ifc"]["machine_authored"] is True
    memories = {
        "results": [
            {"memory_key": key, "said_by": said, "audience_label": "internal"}
            for key, said in (("a", "user"), ("b", "assistant"), ("c", "mixed"), ("d", ""))
        ]
    }
    meta = op_meta("memory.search", memories, memories)
    assert meta is not None
    assert [i["machine_authored"] for i in meta["ifc"]["items"]] == [False, True, True, False]


def test_private_notes_and_live_rows_keep_a_section_from_stating_a_label_not_theirs() -> None:
    """Fails when the memory section states its hits' label though the caller's private
    note reads `personal`, when `_meta.ifc` leaves the note out, or when a live section
    that serves rows of live sources' operations, which carry no label, states its hits'
    label as theirs."""
    from server.transport.lean_results import lean_labels
    from server.transport.result_labels import search_meta

    team = [{"memory_key": k, "audience_label": "group:eng"} for k in ("a", "b")]
    note = {"memory_key": "note", "namespace": "ana-home", "audience_label": "personal"}
    page = {"url": "https://wiki.example.com/rota", "live": True, "audience_label": "personal"}
    row = {"url": "https://wiki.example.com/r1", "live": True}
    full = {
        "memory": {"results": team, "private_results": [note]},
        "live": {"results": [page, {**page, "url": "https://wiki.example.com/on-call"}]},
    }
    full["live"]["op_results"] = [row]
    served = copy.deepcopy(full)
    for section in served.values():
        lean_labels(section)
    assert "audience_label" not in served["memory"] and "audience_label" not in served["live"]
    assert served["memory"]["private_results"][0]["audience_label"] == "personal"
    meta = search_meta(full, served)
    assert meta is not None
    assert [(i["ref"], i["audience_label"]) for i in meta["ifc"]["items"]] == [
        ("a", "group:eng"),
        ("b", "group:eng"),
        ("note", "personal"),
        ("https://wiki.example.com/rota", "personal"),
        ("https://wiki.example.com/on-call", "personal"),
    ]
    assert meta["ifc"]["unlabelled"] == 1


def test_an_empty_declaration_list_survives_beside_a_file_with_no_listing() -> None:
    payload = {"files": [{"path": "one.py", "declarations": []}, {"path": "two.py"}]}
    assert lean(payload) == payload


def _served_tour(
    monkeypatch: pytest.MonkeyPatch, *, extra: str = "", **kwargs: Any
) -> dict[str, Any]:
    from server.code.domain.scope import reset_code_scope, set_code_scope

    source = (
        "Indexed commit " + "a" * 40 + "\n# Repo map\n## Runtime tour\n"
        "### Main paths\n- `src/start.ts` `start:1-8` calls `4→send (12)`\n"
        "### Entry points and nearby code\n- `src/start.ts` (module)\n"
        "## Test examples\n- `tests/start.test.ts` imports `src/start.ts`"
    )
    bound = set_code_scope("acme/code-repo")
    try:
        return _served(
            monkeypatch,
            "code.context_pack",
            {"org": "acme", "namespace": "code-repo", **kwargs},
            {"source": "orientation", "context": source + extra},
            toolset="coding",
            schema_profile="graph",
        )["structuredContent"]
    finally:
        reset_code_scope(bound)


def test_only_complete_repository_tours_suggest_answering(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import degradations
    from server.transport.code_lean import tour_evidence

    out = _served_tour(monkeypatch)
    assert out["next"]["action"] == "answer"
    assert out["evidence"]["revision"] == "Indexed commit " + "a" * 40
    payload = {"source": "orientation", "context": out["context"]}
    assert "next" not in tour_evidence(payload, {"page": "page"})
    for other in [
        dict(payload, partial=True),
        dict(payload, source="task"),
        dict(payload, context=out["context"].split("## Test examples")[0]),
    ]:
        assert "next" not in tour_evidence(other, {})
    assert "next" not in _served_tour(monkeypatch, task="debug queue")
    assert "next" not in _served_tour(monkeypatch, pr_number=10)
    assert "next" not in _served_tour(monkeypatch, extra=" [context truncated to token budget]")
    with degradations.scoped():
        degradations.partial("git_mirror", "source_unread")
        degraded = _served_tour(monkeypatch)
        assert degraded["degraded"] and "next" not in degraded


def test_cut_tours_continue_through_the_listed_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.read_envelope import ReplyBudget, bind_budget

    with bind_budget(ReplyBudget(2048, "call")):
        first = _served_tour(monkeypatch, extra="x" * 4200)
        assert first["cut"]["next"]["tool"] == "loom_op"
        assert first["cut"]["next"]["arguments"]["op"] == "code.context_pack"
        assert "next" not in first and "evidence" not in first
        last = _served_tour(monkeypatch, extra="x" * 4200, reply_offset=3500)
        assert "next" not in last and "evidence" not in last
        tight = _served_tour(monkeypatch, extra="x" * 1200)
        assert "cut" not in tight and "next" not in tight
