"""A file listing exposes declarations only for a complete, fresh set of paths."""

from __future__ import annotations

from itertools import pairwise, permutations
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.api.models_grep import CodeFilesInput
from server.code.app import file_declarations as declarations
from server.code.app import file_links, files
from server.code.domain.units import estimate_json_tokens, reply_chars
from server.code.store.index import CodeRepo
from server.core.errors import BackendTimeoutError
from server.settings import settings
from tests.unit.ch_fake import server_error

HEAD = "f" * 40
REV = "a" * 40
SCOPE = ("org", "code-lib")
ROOT = "entry.py"
MODULE = "pkg/run.py"
F = {"indexed_commit": REV, "loc": 9, "lang": "python", "size_bytes": 100}
SYMBOL = {
    "name": "run",
    "qualified_name": "pkg.run::run",
    "start_line": 1,
    "end_line": 4,
    "tier": "treesitter",
    "kind": "function",
}


@pytest.fixture
def listing(monkeypatch):
    repo = AsyncMock(spec=CodeRepo)
    rows = [{**F, "path": path} for path in (ROOT, MODULE)]
    repo.list_files.return_value = (rows, len(rows))
    repo.file_rows_for_paths.return_value = {f["path"]: {**f, "index_error": ""} for f in rows}
    repo.outline_rows_for_paths.return_value = (
        {MODULE: [{**SYMBOL, "path": MODULE, "indexed_commit": REV, "signature": "hidden"}]},
        "",
    )
    repo.get_states.return_value = {"git_head": HEAD}
    repo.state_generation.return_value = 9
    repo.scip_stale_paths.return_value = set()
    across = AsyncMock()
    across.after.return_value = {"status": "fresh", "commit": HEAD, "stale": False}
    monkeypatch.setattr(files, "as_of_watch", AsyncMock(return_value=across))
    monkeypatch.setattr(files, "CodeRepo", lambda: repo)
    monkeypatch.setattr(files, "schedule_code_trace", Mock())
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(declarations, "repo_for_namespace", lambda *_: None)
    return repo, across.after.return_value


async def _call(*, glob: str = "**", **options: Any):
    return await files.handle_code_files(
        CodeFilesInput(org=SCOPE[0], namespace=SCOPE[1], glob=glob, **options)
    )


async def test_default_files_reads_no_declarations(listing):
    repo, _ = listing
    out = await _call()
    assert out.files == repo.list_files.return_value[0]
    repo.state_generation.assert_not_awaited()
    repo.outline_rows_for_paths.assert_not_awaited()
    repo.file_rows_for_paths.assert_not_awaited()
    repo.edges_for_symbols.assert_not_awaited()


async def test_complete_listing_prices_the_returned_rows_and_keeps_earlier_file_revisions(listing):
    repo, _ = listing
    out = await _call(include_declarations=True)
    assert repo.list_files.await_args.kwargs["glob_re"] == "^.*$"
    assert out.as_of["commit"] == HEAD
    assert out.files == [
        {**F, "path": ROOT, "declarations": []},
        {**F, "path": MODULE, "declarations": [SYMBOL]},
    ]
    assert files.schedule_code_trace.call_args.kwargs["tokens_returned"] == estimate_json_tokens(
        out.files
    )
    assert repo.file_rows_for_paths.await_args.args == (*SCOPE, [ROOT, MODULE])
    call = repo.outline_rows_for_paths.await_args
    assert call.args == (*SCOPE, [ROOT, MODULE]) and call.kwargs["with_revision"]
    assert call.kwargs["max_rows"] == 8193
    assert {"function", "method", "struct", "class", "interface", "enum"} <= set(
        call.kwargs["kinds"]
    )


@pytest.mark.parametrize(
    "change",
    [
        "files_cut",
        "rows_cut",
        "bytes_cut",
        "generation_changed",
        "generation_missing",
        "pending",
        "other_head",
        "stale",
        "unknown",
        "tier_failure",
        "index_error",
        "deleted",
        "revision_changed",
        "different_scope",
        "failed_read",
        "stale_compiler",
        "ambiguous",
    ],
)
async def test_untrusted_listing_omits_the_field_on_every_path(listing, monkeypatch, change):
    repo, freshness = listing
    rows, _ = repo.outline_rows_for_paths.return_value
    live = repo.file_rows_for_paths.return_value
    if change == "files_cut":
        repo.list_files.return_value = repo.list_files.return_value[0], 3
    elif change == "rows_cut":
        repo.outline_rows_for_paths.return_value = rows, MODULE
    elif change == "bytes_cut":
        monkeypatch.setattr(declarations, "_MAX_BYTES", 20)
    elif change == "generation_changed":
        repo.state_generation.side_effect = [9, 10]
    elif change == "generation_missing":
        repo.state_generation.return_value = 0
    elif change == "pending":
        repo.get_states.return_value["dependents_pending"] = "1"
    elif change == "other_head":
        freshness["commit"] = REV
    elif change == "stale":
        freshness["stale"] = True
    elif change == "unknown":
        freshness["status"] = "unknown"
    elif change == "tier_failure":
        freshness["failing_tiers"] = ["scip"]
    elif change == "index_error":
        live[ROOT]["index_error"] = "parse failed"
    elif change == "deleted":
        del live[ROOT]
    elif change == "revision_changed":
        live[ROOT]["indexed_commit"] = HEAD
    elif change == "different_scope":
        monkeypatch.setattr(
            declarations, "repo_for_namespace", lambda *_: Mock(path_prefixes=("pkg/",))
        )
    elif change == "failed_read":
        repo.outline_rows_for_paths.side_effect = TimeoutError
    elif change == "stale_compiler":
        rows[MODULE][0]["tier"] = "scip"
        repo.scip_stale_paths.return_value = {MODULE}
    else:
        rows[MODULE].append({**rows[MODULE][0], "tier": "scip", "end_line": 9})
    out = await _call(include_declarations=True)
    assert len(out.files) == 2 and not any("declarations" in f for f in out.files)
    if change in ("files_cut", "different_scope", "generation_missing"):
        repo.outline_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid",
    [
        {"indexed_commit": ""},
        {"indexed_commit": HEAD},
        {"start_line": 0},
        {"start_line": 6},
        {"end_line": 10},
        {"name": ""},
        {"qualified_name": ""},
        {"path": ROOT},
    ],
)
async def test_one_bad_span_withholds_every_declaration(listing, invalid):
    repo, _ = listing
    repo.outline_rows_for_paths.return_value[0][MODULE][0].update(invalid)
    out = await _call(include_declarations=True)
    assert all("declarations" not in f for f in out.files)


async def test_parser_body_and_one_line_compiler_record_give_one_measured_span(listing):
    repo, _ = listing
    rows = repo.outline_rows_for_paths.return_value[0][MODULE]
    rows.append({**rows[0], "tier": "scip", "end_line": 1})
    out = await _call(include_declarations=True)
    assert out.files[1]["declarations"] == [SYMBOL]
    repo.scip_stale_paths.assert_awaited_once_with(*SCOPE, [MODULE])


@pytest.mark.parametrize("order", list(permutations(range(3))))
@pytest.mark.parametrize("repeated,other", [("treesitter", "scip"), ("scip", "treesitter")])
async def test_one_line_overloads_are_ambiguous_in_every_tier_order(
    listing, order, repeated, other
):
    repo, _ = listing
    symbol = {**SYMBOL, "path": MODULE, "indexed_commit": REV, "end_line": 1}
    rows = [
        {**symbol, "tier": other, "symbol_id": "run(int)"},
        {**symbol, "tier": repeated, "symbol_id": "run(int)"},
        {**symbol, "tier": repeated, "symbol_id": "run(double)"},
    ]
    repo.outline_rows_for_paths.return_value = {MODULE: [rows[i] for i in order]}, ""
    out = await _call(include_declarations=True)
    assert all("declarations" not in file for file in out.files)


async def test_manifest_reads_bounded_batches_without_signatures():
    ch = AsyncMock()
    paths = [f"{i}.py" for i in range(203)]
    ch.query_all.side_effect = [
        [{"path": paths[0], "indexed_commit": REV.encode()}],
        [{"path": paths[200], "indexed_commit": REV.encode()}],
    ]
    rows, capped = await CodeRepo(ch).outline_rows_for_paths(
        *SCOPE, paths, kinds=("function",), max_rows=2, with_revision=True
    )
    assert capped == paths[200]
    assert rows[paths[0]][0]["indexed_commit"] == REV
    calls = ch.query_all.await_args_list
    assert [c.args[1]["limit"] for c in calls] == [2, 1]
    for call in calls:
        sql, params = call.args
        assert len(params["paths"]) <= 200
        assert (params["org"], params["ns"]) == SCOPE
        assert "FINAL" in sql and "tombstoned_at IS NULL" in sql
        assert "indexed_commit" in sql and "signature" not in sql
        assert call.kwargs["settings"]["result_overflow_mode"] == "throw"


async def test_a_tight_reply_budget_keeps_the_original_paths(listing):
    from server.core.read_envelope import ReplyBudget, bind_budget

    with bind_budget(ReplyBudget(chars=400)):
        out = await _call(include_declarations=True)
    assert len(out.files) == 2 and all("declarations" not in file for file in out.files)


async def test_audience_echo_can_leave_room_only_for_the_paths(listing):
    from server.auth import reach
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.gates import echoed
    from server.transport.reply_budget import HTTP_MEASURE

    audience = "group:" + "a" * 110
    op = OPERATIONS_BY_NAME["code.files"]
    full = await _call(include_declarations=True)
    limit = reply_chars(full.model_dump(mode="json"))
    with reach.bound(reach.Reach(org=SCOPE[0], audience=reach.parse_audience(audience))):
        expected = echoed(op, full).model_dump(mode="json")
        assert HTTP_MEASURE.whole(expected) > limit
        with bind_budget(ReplyBudget(chars=reply_chars(expected))):
            complete = await _call(include_declarations=True, audience=audience)
        assert complete.files == full.files
        with bind_budget(ReplyBudget(chars=limit)):
            out = await _call(include_declarations=True, audience=audience)
        sent = echoed(op, out).model_dump(mode="json")
    assert len(out.files) == 2 and all("declarations" not in file for file in out.files)
    assert sent["audience"] == audience
    assert HTTP_MEASURE.whole(sent) <= limit


async def test_an_oversized_file_of_unknown_language_might_declare_symbols(listing):
    from server.code.app.index.ingest_parse import detect_lang
    from server.code.domain.anchor import language

    path = "launch.unknown"
    assert language(path) == ""
    assert detect_lang(path, b"#!/usr/bin/python\ndef run(): pass\n") == "python"
    repo, _ = listing
    repo.list_files.return_value[0][0].update(path=path, loc=0, lang="")
    repo.file_rows_for_paths.return_value[path] = {
        **repo.list_files.return_value[0][0],
        "chunk_count": 0,
        "index_error": "skipped: 10001 bytes > code_ingest_max_file_bytes (10000)",
    }
    out = await _call(include_declarations=True)
    assert all("declarations" not in file for file in out.files)


def _many_files(repo):
    rows = [{**F, "path": f"src/{i}.py"} for i in range(10)]
    repo.list_files.return_value = (rows, len(rows))
    repo.file_rows_for_paths.return_value = {r["path"]: {**r, "index_error": ""} for r in rows}
    repo.outline_rows_for_paths.return_value = (
        {r["path"]: [{**SYMBOL, "path": r["path"], "indexed_commit": REV}] for r in rows},
        "",
    )
    return rows


@pytest.mark.parametrize("mcp", [False, True])
async def test_resumed_files_stay_plain_when_the_budget_increases(connected, mcp):
    from server.core.read_envelope import bind_budget
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.lean_results import sent_form
    from server.transport.reply_budget import HTTP_MEASURE, Measure, fit_answer, reply_budget

    repo, _ = connected
    rows, _ = repo.list_files.return_value
    for i in range(8):
        path = f"src/{i}.py"
        rows.append({**F, "path": path})
        repo.file_rows_for_paths.return_value[path] = {**F, "path": path, "index_error": ""}
    repo.list_files.return_value = rows, len(rows)
    op = OPERATIONS_BY_NAME["code.files"]

    async def page(args, chars):
        inp = CodeFilesInput.model_validate(args)
        form = sent_form(op.output_model, args) if mcp else None
        measure = Measure(whole=reply_chars, ascii=True) if mcp else HTTP_MEASURE
        with bind_budget(reply_budget(chars, None, mcp=mcp, sent_form=form)):
            out = await files.handle_code_files(inp)
            payload = out.model_dump(mode="json")
            fitted = await fit_answer(
                op,
                out,
                form(payload) if form else payload,
                input_obj=inp,
                auth=None,
                measure=measure,
            )
            return fitted.payload

    args = dict(
        org=SCOPE[0], namespace=SCOPE[1], glob="**", include_declarations=True, include_links=True
    )
    whole = await page(args, None)
    assert whole["files"][0]["links"] == [[0, 1, 0, "calls"]]
    first = await page(args, 1100)
    assert first["files"] and not any("declarations" in f for f in first["files"])
    repo.state_generation.reset_mock()
    repo.edges_for_symbols.reset_mock()
    rest = await page(first["cut"]["next"]["arguments"], None)
    assert not any("declarations" in f for f in rest["files"])
    assert not rest.get("set_changed")
    assert first["files"] + rest["files"] == rows
    repo.state_generation.assert_not_awaited()
    repo.edges_for_symbols.assert_not_awaited()


@pytest.mark.parametrize("unknown", ["include_per_itm", "x" * 400], ids=["typo", "long"])
async def test_http_keeps_the_paths_when_argument_feedback_passes_the_budget(
    listing, monkeypatch, unknown
):
    from server.auth import unmapped_person
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, http
    from server.transport.reply_budget import HTTP_MEASURE

    async def run(op, payload, call):
        return await files.handle_code_files(payload), 0, 0

    repo, _ = listing
    if unknown != "include_per_itm":
        _many_files(repo)
    monkeypatch.setattr(http, "_run_handler", run)
    monkeypatch.setattr(http, "post_handler_rows", AsyncMock())
    monkeypatch.setattr(http, "_emit_event", Mock())
    monkeypatch.setattr(http, "_success_headers", Mock())
    monkeypatch.setattr(unmapped_person, "ignored", lambda: [unmapped_person.HEADER])
    op = OPERATIONS_BY_NAME["code.files"]
    full = await _call(include_declarations=True)
    limit = reply_chars(full.model_dump(mode="json"))
    identity = dict(org=SCOPE[0], namespace=SCOPE[1])
    args = {
        **identity,
        "glob": "**",
        "include_declarations": True,
        unknown: True,
        "reply_chars": limit,
    }
    call = http._HttpCall(request_id="r", raw_body=args, identity=identity)
    body = await http._handled_within_budget(
        op, http.Response(), call, CodeFilesInput.model_validate(args), gates.Replay()
    )
    assert body["ignored_args"] == [unmapped_person.HEADER, unknown]
    if unknown == "include_per_itm":
        assert body["did_you_mean"] == {unknown: "include_per_item"}
    assert HTTP_MEASURE.whole(body) <= limit
    assert body["files"] == listing[0].list_files.return_value[0]


async def test_mcp_declarations_leave_room_for_a_hint(listing):
    from server.core.read_envelope import PAGE_MARGIN_CHARS, bind_budget
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.lean_results import mcp_op_result, sent_form, tool_text
    from server.transport.reply_budget import reply_budget

    model = OPERATIONS_BY_NAME["code.files"].output_model
    form = sent_form(model, {})
    full = await _call(include_declarations=True)
    hint = ("code_unused", "Use code.repos to list the indexed repositories you can read.")

    def hinted(out):
        return tool_text(model, mcp_op_result("code.files", out.model_dump(mode="json"), {}, hint))

    size = reply_chars(form(full.model_dump(mode="json")))
    assert len(hinted(full)) > size
    with bind_budget(reply_budget(size, None, mcp=True, sent_form=form)):
        first = await _call(include_declarations=True)
    assert first.files == listing[0].list_files.return_value[0]
    assert len(hinted(first)) <= size
    with bind_budget(reply_budget(size + PAGE_MARGIN_CHARS, None, mcp=True, sent_form=form)):
        second = await _call(include_declarations=True)
    assert second.files == full.files


async def test_a_failed_reference_lookup_keeps_verified_declarations(listing):
    from server.observability import degradations

    repo, _ = listing
    path = "tests/queries/0_stateless/00001_check.sql"
    repo.list_files.return_value[0][0].update(path=path, lang="sql")
    repo.file_rows_for_paths.return_value[path] = {
        **F,
        "path": path,
        "lang": "sql",
        "index_error": "",
    }
    repo.live_paths_present.side_effect = TimeoutError
    with degradations.scoped():
        out = await _call(include_declarations=True)
        assert any("reference_siblings_unread" in note for note in degradations.current())
    assert out.files[0]["declarations"] == []
    assert out.files[1]["declarations"] == [SYMBOL]


@pytest.fixture
def connected(listing):
    repo, _ = listing
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[MODULE][0]["symbol_id"] = "run"
    rows[ROOT] = [
        {
            **SYMBOL,
            "path": ROOT,
            "name": "start",
            "qualified_name": "entry::start",
            "symbol_id": "start",
            "indexed_commit": HEAD,
        }
    ]
    repo.list_files.return_value[0][0]["indexed_commit"] = HEAD
    repo.file_rows_for_paths.return_value[ROOT]["indexed_commit"] = HEAD
    edge = {
        "tier": "treesitter",
        "edge_kind": "calls",
        "path": ROOT,
        "line": 2,
        "from_symbol_id": "start",
        "from_qualified_name": "entry::start",
        "to_symbol_id": "run",
        "to_qualified_name": "pkg.run::run",
        "indexed_commit": HEAD.encode(),
        "confidence": 0.8999999761581421,  # the parser's 0.9 as a Float32
    }
    repo.edges_for_symbols.return_value = [edge]
    repo.chunk_tag_owners = AsyncMock(
        return_value=[
            {"symbol_id": "run", "path": MODULE, "indexed_commit": REV},
            {"symbol_id": "start", "path": ROOT, "indexed_commit": HEAD.encode()},
        ]
    )
    return repo, edge


@pytest.fixture
def nested_caller(connected):
    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    outer = rows[ROOT][0]
    outer.update(qualified_name="/entry.py::start", end_line=9)
    child = {
        **outer,
        "name": "invoke",
        "qualified_name": "/entry.py::start::invoke",
        "symbol_id": "invoke",
        "start_line": 3,
        "end_line": 6,
    }
    rows[ROOT].append(child)
    edge.update(from_symbol_id="invoke", from_qualified_name=child["qualified_name"], line=4)
    tag = repo.chunk_tag_owners.return_value[1]
    tag["function_chunk"] = (outer["qualified_name"], 1, 9)
    return repo, edge, outer, child, tag


async def test_a_nested_caller_keeps_its_own_position_and_cannot_serve_as_a_target(nested_caller):
    repo, edge, _, child, _ = nested_caller
    repo.edges_for_symbols.return_value.append(
        {
            **edge,
            "path": MODULE,
            "indexed_commit": REV,
            "from_symbol_id": "run",
            "from_qualified_name": edge["to_qualified_name"],
            "to_symbol_id": child["symbol_id"],
            "to_qualified_name": child["qualified_name"],
        }
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[1, 1, 0, "calls"]], []]
    repo.chunk_tag_owners.assert_awaited_once()
    assert repo.chunk_tag_owners.await_args.args[2] == ["invoke", "run", "start"]


@pytest.mark.parametrize(
    "change",
    [
        "missing_parent",
        "stale_parent",
        "other_scope",
        "partial_chunk",
        "split_chunk",
        "other_path",
        "duplicate_tag",
        "conflicting_child",
        "missing_target",
        "disputed_child",
        "disputed_parent",
        "duplicate_parent",
        "duplicate_child",
        "not_enclosed",
        "wrong_module",
        "other_language",
    ],
)
async def test_a_nested_call_needs_one_current_enclosing_function(nested_caller, change):
    repo, edge, outer, child, tag = nested_caller
    rows, _ = repo.outline_rows_for_paths.return_value
    tags = repo.chunk_tag_owners.return_value
    if change == "missing_parent":
        tags.pop()
    elif change == "stale_parent":
        tag["indexed_commit"] = REV
    elif change == "other_scope":
        tag["function_chunk"] = ("/entry.py::other", 1, 9)
    elif change == "partial_chunk":
        tag["function_chunk"] = (outer["qualified_name"], 1, 6)
    elif change == "split_chunk":
        tag["function_chunk"] = ("", 0, 0)
    elif change == "other_path":
        tag["path"] = "elsewhere.py"
    elif change == "duplicate_tag":
        tags.append({**tag, "path": "elsewhere.py"})
    elif change == "conflicting_child":
        tags.append({**tag, "symbol_id": child["symbol_id"], "path": "elsewhere.py"})
    elif change == "missing_target":
        tags.pop(0)
    elif change == "disputed_child":
        repo.edges_for_symbols.return_value.append({**edge, "line": 7})
    elif change == "disputed_parent":
        outer["start_line"] = 2
        tag["function_chunk"] = (outer["qualified_name"], 2, 9)
        repo.edges_for_symbols.return_value.append(
            {
                **edge,
                "line": 1,
                "from_symbol_id": "start",
                "from_qualified_name": outer["qualified_name"],
            }
        )
    elif change in ("duplicate_parent", "duplicate_child"):
        other = outer if change == "duplicate_parent" else child
        rows[ROOT].append({**other, "symbol_id": "twin", "start_line": 7, "end_line": 8})
    elif change == "not_enclosed":
        outer["end_line"] = 5
        tag["function_chunk"] = (outer["qualified_name"], 1, 5)
    elif change == "wrong_module":
        outer["qualified_name"] = "/other.py::start"
        child["qualified_name"] = edge["from_qualified_name"] = "/other.py::start::invoke"
        tag["function_chunk"] = (outer["qualified_name"], 1, 9)
    elif change == "other_language":
        repo.list_files.return_value[0][0]["lang"] = "javascript"
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in f and f["declarations"] for f in out.files)


async def test_an_outer_tag_cannot_spend_an_extra_owner_read(nested_caller, monkeypatch):
    repo, _, _, _, _ = nested_caller
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 2)
    repo.chunk_tag_owners.return_value.pop()
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in f and f["declarations"] for f in out.files)
    repo.chunk_tag_owners.assert_awaited_once()
    assert repo.chunk_tag_owners.await_args.args[2] == ["invoke", "run"]


async def test_a_disputed_sibling_cannot_borrow_the_same_chunk(nested_caller):
    repo, edge, _, child, _ = nested_caller
    rows, _ = repo.outline_rows_for_paths.return_value
    sibling = {
        **child,
        "symbol_id": "sibling",
        "name": "sibling",
        "qualified_name": "/entry.py::start::sibling",
        "start_line": 7,
        "end_line": 8,
    }
    rows[ROOT].append(sibling)
    repo.edges_for_symbols.return_value.extend(
        {
            **edge,
            "from_symbol_id": "sibling",
            "from_qualified_name": sibling["qualified_name"],
            "line": line,
        }
        for line in (8, 9)
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[1, 1, 0, "calls"]], []]
    assert repo.chunk_tag_owners.await_args.args[2] == ["invoke", "run", "start"]


@pytest.mark.parametrize("conflict", ["stale", "two_owners"])
async def test_an_optional_outer_tag_cannot_discard_a_direct_link(nested_caller, conflict):
    repo, _, _, _, tag = nested_caller
    if conflict == "stale":
        tag["indexed_commit"] = REV
    else:
        repo.chunk_tag_owners.return_value.append({**tag, "path": "other.py"})
    repo.chunk_tag_owners.return_value.append(
        {"symbol_id": "invoke", "path": ROOT, "indexed_commit": HEAD}
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[1, 1, 0, "calls"]], []]


@pytest.mark.parametrize("retained", [ROOT, MODULE])
async def test_verified_metadata_cannot_supply_an_older_link_endpoint(connected, retained):
    from server.code.app.index import declaration_digest
    from server.code.domain.extract.treesitter import ParsedFile, Symbol

    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    symbol = rows[retained][0]
    parsed = Symbol(symbol["qualified_name"], symbol["name"], "function", "()", retained, 1, 4)
    symbol.update(symbol_id=parsed.id, indexed_commit="b" * 40)
    live = repo.file_rows_for_paths.return_value[retained]
    live["blob_sha"] = "d" * 40
    live["declaration_digest"] = declaration_digest.parsed(
        ParsedFile(path=retained, lang="python", symbols=[parsed]),
        live["indexed_commit"],
        live["blob_sha"],
    )
    out = await _call(include_declarations=True, include_links=True)
    assert all(r["declarations"] and "links" not in r for r in out.files)
    assert "declaration_digest" not in out.model_dump_json()
    repo.edges_for_symbols.assert_not_awaited()
    rows[retained].append({**symbol, "tier": "scip"})
    assert (await _call(include_declarations=True)).files == repo.list_files.return_value[0]


async def test_file_links_use_only_positions_in_the_returned_declarations(connected):
    repo, edge = connected
    repo.edges_for_symbols.return_value.extend(
        [
            {**edge, "line": 3},
            {**edge, "to_symbol_id": "external", "to_qualified_name": "private::run"},
        ]
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[0, 1, 0, "calls"]], []]
    assert "private" not in out.model_dump_json() and "symbol_id" not in out.model_dump_json()
    call = repo.edges_for_symbols.await_args
    assert call.args == (*SCOPE, ["start", "run"])
    assert call.kwargs["with_revision"] and call.kwargs["direction"] == "callees"
    assert call.kwargs["ordered"] is False
    assert call.kwargs["min_confidence"] == 0.9
    assert call.kwargs["edge_kinds"] == ["calls", "inherits"]
    assert files.schedule_code_trace.call_args.kwargs["tokens_returned"] == estimate_json_tokens(
        out.files
    )


@pytest.mark.parametrize("compiler_first", [True, False])
async def test_equal_compiler_spans_leave_a_verified_parser_link_usable(connected, compiler_first):
    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    for path in (ROOT, MODULE):
        parser = rows[path][0]
        compiler = {**parser, "tier": "scip", "symbol_id": "compiler-" + path}
        rows[path].insert(0 if compiler_first else 1, compiler)
    plain = await _call(include_declarations=True)
    assert [file["declarations"][0]["tier"] for file in plain.files] == ["scip", "scip"]
    linked = await _call(include_declarations=True, include_links=True)
    assert [file["links"] for file in linked.files] == [[[0, 1, 0, "calls"]], []]
    assert [file["declarations"][0]["tier"] for file in linked.files] == [
        "treesitter",
        "treesitter",
    ]
    assert repo.edges_for_symbols.await_args.args == (*SCOPE, ["start", "run"])
    assert "symbol_id" not in linked.model_dump_json() and "hidden" not in linked.model_dump_json()
    assert (await _call(include_declarations=True)).files == plain.files


@pytest.mark.parametrize("case", ["weak", "compiler", "unowned", "budget"])
async def test_tied_compiler_spans_stay_visible_without_the_parser_link(connected, case):
    from server.core.read_envelope import ReplyBudget, bind_budget

    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[ROOT].append({**rows[ROOT][0], "tier": "scip"})
    plain = await _call(include_declarations=True)
    if case == "weak":
        edge["confidence"] = 0.6
    if case == "compiler":
        edge["tier"] = "scip"
    if case == "unowned":
        repo.chunk_tag_owners.return_value = []
    size = reply_chars(plain.model_dump(mode="json")) if case == "budget" else 100_000
    with bind_budget(ReplyBudget(chars=size)):
        out = await _call(include_declarations=True, include_links=True)
    assert out.files[0]["declarations"] == plain.files[0]["declarations"]
    assert out.files[0]["declarations"][0]["tier"] == "scip"
    assert not any(row.get("links") for row in out.files)
    if case == "budget":
        assert out.files == plain.files


async def test_longer_compiler_span_cannot_stand_in_for_the_parser_body(connected):
    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[MODULE][0]["end_line"] = 1
    rows[MODULE].append({**rows[MODULE][0], "end_line": 3, "tier": "scip"})
    out = await _call(include_declarations=True, include_links=True)
    assert out.files[1]["declarations"][0]["tier"] == "scip"
    assert all("links" not in row for row in out.files)
    repo.edges_for_symbols.assert_not_awaited()


@pytest.mark.parametrize("limit", [2, 3])
async def test_a_tied_declaration_cannot_evict_a_parser_link(connected, monkeypatch, limit):
    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    other = {
        **rows[ROOT][0],
        "qualified_name": "entry::other",
        "name": "other",
        "symbol_id": "other",
    }
    rows[ROOT].extend([other, {**other, "tier": "scip"}])
    monkeypatch.setattr(file_links, "_MAX_SYMBOLS", limit)
    out = await _call(include_declarations=True, include_links=True)
    assert [file["links"] for file in out.files] == [[[0, 1, 0, "calls"]], []]
    assert out.files[0]["declarations"][1]["tier"] == "scip"
    assert len(repo.edges_for_symbols.await_args.args[2]) == limit


async def test_file_links_follow_file_order_and_collapsed_declarations(connected):
    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    repo.list_files.return_value[0].reverse()
    for path in (ROOT, MODULE):
        first = rows[path][0]
        first["kind"] = "class"
        rows[path].insert(0, {**first, "tier": "scip", "end_line": 1})
        rows[path].insert(
            0, {**first, "qualified_name": f"{path}::other", "symbol_id": path, "name": "other"}
        )
    edge.update(edge_kind="inherits", line=1)
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[], [[1, 0, 1, "inherits"]]]


@pytest.mark.parametrize(
    "change",
    [
        {"tier": "scip"},
        {"edge_kind": "writes"},
        {"resolved": False},
        {"to_symbol_id": "somewhere_else"},
        {"confidence": 0.6},
    ],
)
async def test_file_links_exclude_unrelated_or_weak_edges(connected, change):
    _, edge = connected
    edge.update(change)
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[], []]


@pytest.mark.parametrize(
    "change",
    [
        {"indexed_commit": REV},
        {"path": MODULE},
        {"line": 5},
        {"from_qualified_name": "different::start"},
        {"to_qualified_name": "different::run"},
    ],
)
async def test_one_inconsistent_site_withholds_all_links_and_keeps_declarations(connected, change):
    repo, edge = connected
    repo.edges_for_symbols.return_value.append({**edge, **change})
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in r and r["declarations"] for r in out.files)
    repo.chunk_tag_owners.assert_not_awaited()


@pytest.mark.parametrize("glob", ["**", "**/*.py"])
@pytest.mark.parametrize("position", [0, 1])
async def test_a_link_needs_independent_owner_evidence_at_both_ends(connected, glob, position):
    repo, _ = connected
    same = repo.chunk_tag_owners.return_value[position]
    out = await _call(include_declarations=True, include_links=True, glob=glob)
    assert out.files[0]["links"] == [[0, 1, 0, "calls"]]
    args = repo.chunk_tag_owners.await_args.args
    assert args[:3] == (*SCOPE, ["run", "start"])
    # The symbol-table key can collapse two platform files into one owner.
    repo.chunk_tag_owners.return_value.append({**same, "path": "outside/run.h"})
    out = await _call(include_declarations=True, include_links=True, glob=glob)
    assert all("links" not in r and r["declarations"] for r in out.files)
    assert "outside" not in out.model_dump_json()


@pytest.mark.parametrize("change", [None, {"indexed_commit": "e" * 40}, {"path": "other.py"}])
async def test_missing_or_stale_chunk_evidence_withholds_links(connected, change):
    repo, _ = connected
    witnesses = repo.chunk_tag_owners.return_value
    if change:
        witnesses[1].update(change)
    else:
        witnesses.pop()
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in r and r["declarations"] for r in out.files)


async def test_inheritance_cannot_point_to_a_function(connected):
    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[ROOT][0]["kind"] = "class"
    edge["edge_kind"] = "inherits"
    out = await _call(include_declarations=True, include_links=True)
    assert all(not row.get("links") for row in out.files)


@pytest.mark.parametrize(
    ("read", "error", "route"),
    [
        ("edges_for_symbols", TimeoutError(), "timeout"),
        ("edges_for_symbols", BackendTimeoutError(), "timeout"),
        ("chunk_tag_owners", server_error("Timeout exceeded", 159), "timeout"),
        ("chunk_tag_owners", server_error("Cannot read all data", 33), "unavailable"),
    ],
)
async def test_a_failed_link_read_keeps_verified_declarations(
    connected, monkeypatch, read, error, route
):
    repo, _ = connected
    attrs = Mock()
    monkeypatch.setattr(file_links, "span_attrs", attrs)
    getattr(repo, read).side_effect = error
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in r and r["declarations"] for r in out.files)
    assert attrs.call_args.kwargs["route"] == route


async def test_a_file_reply_too_small_for_links_still_fits_its_declarations(connected):
    from server.core.read_envelope import ReplyBudget, bind_budget

    full = await _call(include_declarations=True, include_links=True)
    payload = full.model_dump(mode="json")
    for row in payload["files"]:
        del row["links"]
    with bind_budget(ReplyBudget(chars=reply_chars(payload))):
        out = await _call(include_declarations=True, include_links=True)
    assert out.files == payload["files"]


async def test_a_later_batch_that_exceeds_the_shared_site_limit_drops_all_links(
    connected, monkeypatch
):
    repo, edge = connected
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 1)
    monkeypatch.setattr(file_links, "_MAX_SITES", 1)
    reverse = {
        **edge,
        "path": MODULE,
        "from_symbol_id": "run",
        "from_qualified_name": "pkg.run::run",
        "to_symbol_id": "start",
        "to_qualified_name": "entry::start",
        "indexed_commit": REV,
    }
    repo.edges_for_symbols.side_effect = [[reverse], [edge]]
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in r and r["declarations"] for r in out.files)
    batches = repo.edges_for_symbols.await_args_list
    assert [c.args[2] for c in batches] == [["run"], ["start"]]
    assert [c.kwargs["limit"] for c in batches] == [2, 1]


async def test_too_many_declarations_skip_the_graph_read(connected, monkeypatch):
    repo, _ = connected
    monkeypatch.setattr(file_links, "_MAX_SYMBOLS", 1)
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in r and r["declarations"] for r in out.files)
    repo.edges_for_symbols.assert_not_awaited()


def _extra_callers(repo, count, *, tied=False):
    rows, _ = repo.outline_rows_for_paths.return_value
    for _ in range(count):
        name = f"other{len(rows[ROOT])}"
        row = {
            **rows[ROOT][0],
            "qualified_name": f"entry::{name}",
            "name": name,
            "symbol_id": name,
        }
        rows[ROOT].append(row)
        if tied:
            rows[ROOT].append({**row, "tier": "scip"})


async def test_link_order_does_not_depend_on_edge_order(connected):
    repo, edge = connected
    _extra_callers(repo, 1)
    other = {**edge, "from_symbol_id": "other1", "from_qualified_name": "entry::other1"}
    repo.chunk_tag_owners.return_value.append(
        {"symbol_id": "other1", "path": ROOT, "indexed_commit": HEAD}
    )
    for order in permutations([edge, other, {**edge, "line": 3}]):
        repo.edges_for_symbols.return_value = list(order)
        out = await _call(include_declarations=True, include_links=True)
        assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"], [1, 1, 0, "calls"]], []]


@pytest.mark.parametrize("count", [2560, 3500, 3501])
async def test_sparse_links_can_spend_seven_reads_on_edges(connected, count):
    repo, edge = connected
    _extra_callers(repo, count - 2)
    ch = AsyncMock()
    ch.query_all.side_effect = lambda sql, params: [edge] if "start" in params["ids"] else []
    repo.edges_for_symbols = CodeRepo(ch).edges_for_symbols
    out = await _call(include_declarations=True, include_links=True)
    if count > 3500:
        assert all("links" not in f and f["declarations"] for f in out.files)
        ch.query_all.assert_not_awaited()
        return
    reads = ch.query_all.await_args_list
    batches = [c.args[1]["ids"] for c in reads]
    assert max(map(len, batches)) <= 500 and sum(map(len, batches)) == count
    assert all(max(a) < min(b) for a, b in pairwise(batches))
    assert all("ORDER BY" not in c.args[0] for c in reads)
    assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"]], []]
    assert repo.chunk_tag_owners.await_count == 1


async def test_optional_ties_do_not_expand_an_ordinary_four_batch_graph(connected, monkeypatch):
    repo, edge = connected
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 1)
    _extra_callers(repo, 2)
    _extra_callers(repo, 1, tied=True)
    repo.edges_for_symbols.side_effect = [[], [], [], [edge]]
    repo.chunk_tag_owners.side_effect = [[r] for r in repo.chunk_tag_owners.return_value]
    out = await _call(include_declarations=True, include_links=True)
    assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"]], []]
    assert repo.edges_for_symbols.await_count == 4


async def test_more_endpoints_than_owner_slots_skips_verification(connected, monkeypatch):
    repo, edge = connected
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 2)
    _extra_callers(repo, 11)
    other = {**edge, "from_symbol_id": "other1", "from_qualified_name": "entry::other1"}
    repo.edges_for_symbols.side_effect = [[other]] + [[]] * 5 + [[edge]]
    out = await _call(include_declarations=True, include_links=True)
    assert all("links" not in f and f["declarations"] for f in out.files)
    repo.chunk_tag_owners.assert_not_awaited()


async def test_disputed_pairs_leave_the_last_two_owner_reads_for_an_unrelated_link(
    connected, monkeypatch
):
    repo, edge = connected
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 1)
    _extra_callers(repo, 3)
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[MODULE].append(
        {
            **rows[MODULE][0],
            "name": "helper",
            "symbol_id": "helper",
            "qualified_name": "pkg.run::helper",
        }
    )
    other = {
        **edge,
        "from_symbol_id": "other1",
        "from_qualified_name": "entry::other1",
        "to_symbol_id": "helper",
        "to_qualified_name": "pkg.run::helper",
    }
    reverse = {
        **edge,
        "path": MODULE,
        "indexed_commit": REV,
        "from_symbol_id": "helper",
        "from_qualified_name": "pkg.run::helper",
        "to_symbol_id": "other1",
        "to_qualified_name": "entry::other1",
    }
    # An out-of-span site disqualifies other1 in both directions. Only it uses helper.
    sites = [edge, other, reverse, {**other, "line": 5}]
    repo.edges_for_symbols.side_effect = lambda org, ns, ids, **kw: [
        site for site in sites if site["from_symbol_id"] in ids
    ]
    repo.chunk_tag_owners.side_effect = [[r] for r in repo.chunk_tag_owners.return_value]
    out = await _call(include_declarations=True, include_links=True)
    assert repo.edges_for_symbols.await_count == 6
    assert [c.args[2] for c in repo.chunk_tag_owners.await_args_list] == [["run"], ["start"]]
    assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"]], []]


@pytest.mark.parametrize(
    ("callers", "retry_at", "sent", "owner_batches", "linked"),
    [
        (5, 1, 8, 2, True),
        (6, 0, 8, 2, True),
        (6, 1, 7, 0, False),
        (6, 8, 8, 2, False),
        (7, 0, 7, 0, False),
        (7, 7, 7, 0, False),
    ],
)
async def test_file_link_reads_reserve_owners_and_charge_retries(
    connected, monkeypatch, callers, retry_at, sent, owner_batches, linked
):
    from clickhouse_connect.driver.exceptions import OperationalError

    from tests.unit.test_ch_client_hygiene import _NET, _client, _FakeAsync

    repo, edge = connected
    _extra_callers(repo, callers - 2)
    monkeypatch.setattr(file_links, "EDGE_READ_IDS_MAX", 1)
    monkeypatch.setattr(file_links, "_SECONDS", 10)
    plan = {"SELECT": [None] * (retry_at - 1) + [OperationalError(_NET)]} if retry_at else {}
    client = _client(monkeypatch, _FakeAsync(plan=plan))

    async def edges(org, ns, ids, **kwargs):
        await client.query_all("SELECT 1")
        return [edge] if ids == ["start"] else []

    async def owners(org, ns, ids, model, *, with_function):
        await client.query_all("SELECT 2")
        return [r for r in repo.chunk_tag_owners.return_value if r["symbol_id"] in ids]

    repo.edges_for_symbols.side_effect = edges
    repo.chunk_tag_owners.side_effect = owners
    out = await _call(include_declarations=True, include_links=True)
    assert sum(len(driver.calls) for driver in client.fakes) == sent
    assert repo.chunk_tag_owners.await_count == owner_batches
    if linked:
        assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"]], []]
    else:
        assert all("links" not in f and f["declarations"] for f in out.files)


@pytest.mark.parametrize("repair", [False, True])
async def test_graph_reads_end_before_the_publication_check(connected, repair):
    repo, edge = connected

    async def moved(*args, **kwargs):
        if repair:
            repo.get_states.return_value["dependents_pending"] = "1"
        else:
            repo.state_generation.return_value += 1
        return [edge]

    repo.edges_for_symbols.side_effect = moved
    out = await _call(include_declarations=True, include_links=True)
    assert out.files == repo.list_files.return_value[0]


async def test_a_refused_edge_read_is_not_a_missing_graph(connected):
    repo, _ = connected
    repo.edges_for_symbols.side_effect = PermissionError
    with pytest.raises(PermissionError):
        await _call(include_declarations=True, include_links=True)


async def test_a_compiler_row_cannot_hide_a_second_owner_of_a_parser_id(connected):
    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    duplicate = {**rows[MODULE][0], "path": ROOT, "indexed_commit": HEAD}
    rows[ROOT].extend([duplicate, {**duplicate, "tier": "scip"}])
    out = await _call(include_declarations=True, include_links=True)
    assert out.files[0]["declarations"][1]["tier"] == "scip"
    assert all("links" not in r for r in out.files)
    repo.edges_for_symbols.assert_not_awaited()


@pytest.mark.parametrize(
    ("listed", "age", "budget_ms", "edge_ms", "owner_ms", "keep", "scale", "limit_ms"),
    [
        (20, 0, 400, 65, 65, True, 1, 100),
        (150, 0, 400, 75, 70, True, 1, 100),
        (150, 0, 400, 75, 80, False, 1, 100),
        (0, 150, 400, 75, 80, False, 1, 100),
        (20, 0, 240, 65, 65, False, 1, 100),
        (20, 0, 0, 45, 45, True, 1, 100),
        (20, 0, 0, 55, 55, False, 1, 100),
        (0, 0, 4000, 95, 110, False, 1, 100),
        (20, 0, 600, 120, 130, True, 1.5, 150),
        (20, 0, 800, 190, 190, True, 2, 200),
        (20, 0, 8000, 190, 211, False, 20, 200),
        (0, 560, 800, 60, 85, False, 2, 140),
        (0, 710, 800, 55, 55, False, 2, 100),
    ],
)
async def test_file_links_share_spare_listing_time(
    connected, monkeypatch, listed, age, budget_ms, edge_ms, owner_ms, keep, scale, limit_ms
):
    from server.core import ch, request_work
    from server.observability import budgets
    from tests.unit.clock_fake import ManualClock

    repo, edge = connected
    clock = ManualClock()
    monkeypatch.setattr(files, "time", clock)
    monkeypatch.setattr(file_links, "time", clock)
    monkeypatch.setattr(request_work, "age_s", lambda: age / 1000)
    monkeypatch.setattr(budgets, "effective_budget_ms", lambda *_: budget_ms)
    monkeypatch.setattr(settings, "latency_budget_multiplier", scale)

    async def paths(*args, **kwargs):
        clock.advance(listed / 1000)
        return repo.list_files.return_value

    async def edges(*args, **kwargs):
        clock.advance(edge_ms / 1000)
        return [edge]

    limits = []

    async def owners(*args, **kwargs):
        limits.append(ch.statement_settings("SELECT 1")["max_execution_time"])
        clock.advance(owner_ms / 1000)
        return repo.chunk_tag_owners.return_value

    repo.list_files.side_effect = paths
    repo.edges_for_symbols.side_effect = edges
    repo.chunk_tag_owners.side_effect = owners
    out = await _call(include_declarations=True, include_links=True)
    assert limits == pytest.approx([limit_ms / 1000])
    if keep:
        assert [f["links"] for f in out.files] == [[[0, 1, 0, "calls"]], []]
    else:
        assert all("links" not in f and f["declarations"] for f in out.files)


async def test_an_incomplete_edge_read_cannot_supply_links_or_spoil_the_listing(connected):
    from server.core import ch
    from server.observability import degradations

    repo, edge = connected
    observed = {}

    async def incomplete(*args, **kwargs):
        observed.update(ch.statement_settings("SELECT 1"))
        degradations.partial("code_index", "incomplete")
        return [edge]

    repo.edges_for_symbols.side_effect = incomplete
    with degradations.scoped():
        out = await _call(include_declarations=True, include_links=True)
        assert degradations.keepable()
    assert all("links" not in r and r["declarations"] for r in out.files)
    assert observed["max_execution_time"] == 0.1
    assert observed["max_result_rows"] == 4097
    assert observed["max_result_bytes"] == 2 << 20
    assert observed["max_memory_usage"] == 64 << 20
    assert observed["select_sequential_consistency"] == 1
    assert observed["readonly"] == 2


async def test_a_class_initializer_call_cannot_discard_a_function_link(connected):
    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    classifier = {
        **rows[ROOT][0],
        "kind": "class",
        "name": "Factory",
        "qualified_name": "entry::Factory",
        "symbol_id": "factory",
    }
    rows[ROOT].append(classifier)
    repo.edges_for_symbols.return_value.append(
        {**edge, "from_symbol_id": "factory", "from_qualified_name": "entry::Factory"}
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[0, 1, 0, "calls"]], []]


async def test_test_declarations_are_visible_but_do_not_spend_the_link_budget(
    connected, monkeypatch
):
    repo, _ = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    path = "tests/test_factory.py"
    spec = {**F, "path": path, "indexed_commit": HEAD}
    repo.list_files.return_value = ([*repo.list_files.return_value[0], spec], 3)
    repo.file_rows_for_paths.return_value[path] = {**spec, "index_error": ""}
    rows[path] = [
        {**rows[ROOT][0], "path": path, "qualified_name": "tests::start", "symbol_id": "case"}
    ]
    monkeypatch.setattr(file_links, "_MAX_SYMBOLS", 2)
    out = await _call(include_declarations=True, include_links=True)
    assert out.files[2]["declarations"][0]["qualified_name"] == "tests::start"
    assert [r["links"] for r in out.files] == [[[0, 1, 0, "calls"]], [], []]
    assert repo.edges_for_symbols.await_args.args[2] == ["start", "run"]


@pytest.mark.parametrize("line", [1, 9, None])
async def test_a_disputed_or_untagged_owner_is_excluded_in_both_directions(connected, line):
    repo, edge = connected
    rows, _ = repo.outline_rows_for_paths.return_value
    rows[ROOT][0]["start_line"] = 2
    unrelated = {
        **rows[ROOT][0],
        "name": "inspect_job",
        "start_line": 5,
        "end_line": 7,
        "qualified_name": "entry::inspect_job",
        "symbol_id": "inspect_job",
    }
    rows[ROOT].append(unrelated)
    repo.chunk_tag_owners.return_value[1]["symbol_id"] = "inspect_job"
    repo.edges_for_symbols.return_value.extend(
        [
            {
                **edge,
                "line": 6,
                "from_symbol_id": "inspect_job",
                "from_qualified_name": "entry::inspect_job",
            },
            {
                **edge,
                "path": MODULE,
                "indexed_commit": REV.encode(),
                "from_symbol_id": "run",
                "from_qualified_name": edge["to_qualified_name"],
                "to_symbol_id": "start",
                "to_qualified_name": edge["from_qualified_name"],
            },
            {**edge, "line": line or 3},
        ]
    )
    out = await _call(include_declarations=True, include_links=True)
    assert [r["links"] for r in out.files] == [[[1, 1, 0, "calls"]], []]
    assert out.files[0]["declarations"][0]["name"] == "start"


async def test_declarations_alone_skip_the_graph_read(connected):
    repo, _ = connected
    out = await _call(include_declarations=True)
    assert all("links" not in f and "declarations" in f for f in out.files)
    repo.edges_for_symbols.assert_not_awaited()


async def test_links_without_declarations_cannot_expand_a_plain_listing(connected):
    repo, _ = connected
    out = await _call(include_links=True)
    assert all("links" not in f and "declarations" not in f for f in out.files)
    repo.edges_for_symbols.assert_not_awaited()
    repo.outline_rows_for_paths.assert_not_awaited()


@pytest.fixture
def script_listing(listing):
    from server.code.app.index import declaration_digest
    from server.code.domain.extract.lang_typescript import parse_typescript

    repo, _ = listing
    path = "lib.ts"
    pf = parse_typescript(
        path,
        b"""export function factory() {
  function readFrame() {
    return 1
  }
  return readFrame
}
""",
    )
    file = {**F, "lang": pf.lang, "path": path}
    repo.list_files.return_value = ([file], 1)
    blob = "d" * 40
    repo.file_rows_for_paths.return_value = {
        path: {
            **file,
            "index_error": "",
            "blob_sha": blob,
            "declaration_digest": declaration_digest.parsed(pf, REV, blob),
        }
    }
    rows = [
        {
            "indexed_commit": REV,
            "path": path,
            "tier": "treesitter",
            "symbol_id": s.id,
            "name": s.name,
            "qualified_name": s.qualified_name,
            "kind": s.kind,
            "start_line": s.start_line,
            "end_line": s.end_line,
        }
        for s in pf.symbols
        if s.kind in (*declaration_digest.KINDS, "local_function")
    ]
    assert [r["kind"] for r in rows] == ["function", "local_function"]

    def read(*args, kinds, **kwargs):
        return {path: [r for r in rows if r["kind"] in kinds]}, ""

    repo.outline_rows_for_paths.side_effect = read
    return repo, rows


async def test_local_functions_have_separate_positions_in_their_enclosing_declaration(
    script_listing,
):
    repo, _ = script_listing
    (scoped,) = (await _call(include_declarations=True, include_links=True)).files
    assert scoped["local_functions"] == {"total": 1, "spans": [[0, "readFrame", 2, 4]]}
    assert [d["name"] for d in scoped["declarations"]] == ["factory"]
    repo.outline_rows_for_paths.assert_awaited_once()
    (plain,) = (await _call(include_declarations=True)).files
    assert plain == {k: v for k, v in scoped.items() if k != "local_functions"}
    assert "local_function" not in repo.outline_rows_for_paths.await_args.kwargs["kinds"]
    repo.edges_for_symbols.assert_not_awaited()


@pytest.mark.parametrize(
    "change", ["stale", "owner_stale", "tier", "owner", "interval", "key", "path", "duplicate"]
)
async def test_bad_local_evidence_leaves_the_regular_declarations_intact(script_listing, change):
    _, rows = script_listing
    owner, local = rows
    if change == "stale":
        local["indexed_commit"] = HEAD
    elif change == "owner_stale":
        owner["indexed_commit"] = HEAD
    elif change == "tier":
        local["tier"] = "scip"
    elif change == "owner":
        local["qualified_name"] = "other::factory::readFrame"
    elif change == "interval":
        local["end_line"] = 7
    elif change == "key":
        local["name"] = "readFrame"
    elif change == "path":
        local["path"] = "other.ts"
    elif change == "duplicate":
        rows.append(dict(local))
    (file,) = (await _call(include_declarations=True, include_links=True)).files
    assert "local_functions" not in file
    assert [d["name"] for d in file["declarations"]] == ["factory"]


async def test_local_functions_cannot_crowd_declarations_out_of_a_small_reply(
    script_listing, monkeypatch
):
    plain = await _call(include_declarations=True)
    monkeypatch.setattr(declarations, "_MAX_BYTES", reply_chars(plain.model_dump(mode="json")) + 2)
    assert (await _call(include_declarations=True, include_links=True)).files == plain.files
    assert plain.files[0]["declarations"]


@pytest.mark.parametrize("cut", ["row", "byte", "batch"])
async def test_local_row_limit_retries_ordinary_listing_once(script_listing, cut):
    repo, _ = script_listing
    read = repo.outline_rows_for_paths.side_effect

    def capped(*args, kinds, **kwargs):
        if "local_function" in kinds:
            if cut == "byte":
                raise RuntimeError("Code: 307. Result too large")
            if cut == "row":
                raise RuntimeError("Code: 158. Too many rows")
            return {}, "lib.ts"
        return read(*args, kinds=kinds, **kwargs)

    repo.outline_rows_for_paths.side_effect = capped
    (file,) = (await _call(include_declarations=True, include_links=True)).files
    assert "local_functions" not in file
    assert [d["name"] for d in file["declarations"]] == ["factory"]
    assert repo.outline_rows_for_paths.await_count == 2
