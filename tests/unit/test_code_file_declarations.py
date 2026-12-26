"""A file listing exposes declarations only for a complete, fresh set of paths."""

from __future__ import annotations

from itertools import permutations
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.api.models_grep import CodeFilesInput
from server.code.app import file_declarations as declarations
from server.code.app import files
from server.code.domain.units import estimate_json_tokens, reply_chars
from server.code.store.index import CodeRepo
from server.settings import settings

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


async def _call(**options: Any):
    return await files.handle_code_files(
        CodeFilesInput(org=SCOPE[0], namespace=SCOPE[1], glob="**", **options)
    )


async def test_default_files_reads_no_declarations(listing):
    repo, _ = listing
    out = await _call()
    assert out.files == repo.list_files.return_value[0]
    repo.state_generation.assert_not_awaited()
    repo.outline_rows_for_paths.assert_not_awaited()
    repo.file_rows_for_paths.assert_not_awaited()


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
