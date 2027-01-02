"""A localization preview uses verified file lines and preserves the ranking's locations."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.api.models_search import CodeSearchInput
from server.code.app import common, read, search, search_memo
from server.code.app.search import handler, shared
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.transport import lean_results

COMMIT = "b" * 40
QUERY = "where does the queue process jobs"
BODY = b"# before\n    def run(self):\r\n\n\treturn 1\n# after\n"


def _fake_git(monkeypatch, show):
    async def local(batch, commit, path, *, max_bytes):
        return await show(batch.git_dir, commit, path, max_bytes=max_bytes)

    monkeypatch.setattr(read.gitrepo, "show_file", show)
    monkeypatch.setattr(read.gitrepo.LocalBlobBatch, "read", local)


@pytest.fixture
def ranked(monkeypatch):
    for key, value in (
        ("code_intel_enabled", True),
        ("code_org", "org"),
        ("code_namespace", "ns"),
        ("code_risk_annotations", True),
        ("code_search_memo_enabled", True),
    ):
        monkeypatch.setattr(settings, key, value)
    data = SimpleNamespace(
        blobs={f"src/{p}.py": BODY for p in "abcd"},
        fetched=[],
        traces=[],
        units=[],
        index={},
        as_of={"commit": "a" * 40},
    )
    for rank, letter in enumerate("aabcd"):
        path = f"src/{letter}.py"
        data.index[path] = dict(
            indexed_commit=COMMIT,
            index_error="",
            loc=5,
            chunk_count=1,
            blob_sha=blob_sha(BODY),
            lang="python",
        )
        data.units.append(
            CodeUnit(
                unit_id=str(rank),
                path=path,
                start_line=2,
                end_line=5,
                score=1 / (rank + 1),
                description="retrieval description" * 200,
                body="synthetic",
                via="lexical",
            )
        )

    async def files(org, ns, paths):
        assert (org, ns) == ("org", "ns")
        return {p: data.index[p] for p in paths if p in data.index}

    async def show(git_dir, revision, path, *, max_bytes):
        assert git_dir == "mirror" and revision == COMMIT and max_bytes
        data.fetched.append(path)
        return data.blobs[path]

    async def run(repo, org, ns, *, top_k, **kwargs):
        assert kwargs["risk_prefetch"] is None
        res = search.CodeSearchResult(
            pool=data.units, budget=kwargs["budget"], preview_reader=kwargs.get("preview_reader")
        )
        await shared.fill_page(
            repo,
            org,
            ns,
            res,
            data.units,
            top_k=top_k,
            bodies=kwargs["bodies"],
            token_budget=kwargs["token_budget"],
        )
        return res

    monkeypatch.setattr(handler, "CodeRepo", lambda: SimpleNamespace(file_rows_for_paths=files))
    monkeypatch.setattr(handler, "resolve_code_thresholds", AsyncMock(return_value=(0, 0, 0)))
    monkeypatch.setattr(handler, "embedding_coverage_note", AsyncMock(return_value=""))
    monkeypatch.setattr(handler, "_search_embedder", lambda _: (None, "m"))
    across = SimpleNamespace(
        org="org",
        ns="ns",
        repo=handler.CodeRepo(),
        applied=None,
        applied_after=None,
        after=AsyncMock(return_value=data.as_of),
    )
    monkeypatch.setattr(handler, "as_of_watch", AsyncMock(return_value=across))
    monkeypatch.setattr(handler, "schedule_code_trace", lambda **kw: data.traces.append(kw))
    monkeypatch.setattr(search, "search", run)
    monkeypatch.setattr(search_memo, "get", AsyncMock(side_effect=AssertionError))
    from server.code.app.search import preview as preview_module

    for module in (read, preview_module):
        monkeypatch.setattr(
            module, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=("src/",))
        )
    monkeypatch.setattr(read, "present_dir", AsyncMock(return_value="mirror"))
    _fake_git(monkeypatch, show)
    return data


async def preview(**kwargs):
    return await handler.handle_code_search(
        CodeSearchInput(query=QUERY, bodies="preview", **kwargs)
    )


@pytest.mark.parametrize(
    ("enabled", "fields"),
    [
        (True, {"bodies": "preview"}),
        (True, {"bodies": "paths"}),
        (True, {"bodies": "none", "fresh": True}),
        (True, {"bodies": "none", "exclude_unit_ids": ["omitted"]}),
        (False, {"bodies": "none"}),
    ],
)
async def test_a_search_that_cannot_replay_skips_the_memo_key(ranked, monkeypatch, enabled, fields):
    monkeypatch.setattr(settings, "code_search_memo_enabled", enabled)
    monkeypatch.setattr(settings, "code_search_cursor_enabled", False)
    key = Mock(wraps=search_memo.key_for)
    monkeypatch.setattr(search_memo, "key_for", key)
    request = CodeSearchInput(query=QUERY, annotate=False, **fields)
    result = await handler.handle_code_search(request)
    assert result.results[0].unit_id == ranked.units[0].unit_id
    key.assert_not_called()


async def test_a_cacheable_search_stores_the_answer_under_its_lookup_key(ranked, monkeypatch):
    monkeypatch.setattr(settings, "code_search_cursor_enabled", False)
    lookup, store = AsyncMock(return_value=None), Mock()
    monkeypatch.setattr(search_memo, "get", lookup)
    monkeypatch.setattr(search_memo, "put", store)
    request = CodeSearchInput(query=QUERY, annotate=False, bodies="none")
    result = await handler.handle_code_search(request)
    assert result.results[0].unit_id == ranked.units[0].unit_id
    key = lookup.await_args.args[2]
    assert key
    store.assert_called_once_with("org", "ns", key, result, indexed_commit=ranked.as_of["commit"])


@pytest.fixture
def expansion(ranked, monkeypatch):
    monkeypatch.setattr(settings, "code_search_cursor_enabled", False)
    model = SimpleNamespace(complete=AsyncMock(return_value=SimpleNamespace(text="process_jobs")))
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: model)
    cap = AsyncMock(return_value=False)
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", cap)
    run = AsyncMock(wraps=search.search)
    monkeypatch.setattr(search, "search", run)
    lookup, store = AsyncMock(return_value=None), Mock()
    monkeypatch.setattr(search_memo, "get", lookup)
    monkeypatch.setattr(search_memo, "put", store)
    return SimpleNamespace(complete=model.complete, cap=cap, run=run, lookup=lookup, store=store)


@pytest.mark.parametrize("stale", [False, True])
async def test_a_repeated_search_reuses_the_expanded_ranking(ranked, expansion, stale):
    request = CodeSearchInput(query=QUERY, annotate=False, bodies="none", expand=True)
    first = await handler.handle_code_search(request)
    expansion.complete.assert_awaited_once()
    assert expansion.run.await_args.kwargs["extra_terms"] == ["process_jobs"]
    assert first.retrieval_work["llm_query_expand_calls"] == 1
    assert "stage_ms_query_expand" in first.retrieval_work
    assert "query_expand" in ranked.traces[0]["stage_ms"]
    org, ns, key, answer = expansion.store.call_args.args
    expansion.lookup.return_value = {
        "payload": answer.model_dump_json(exclude={"trace_run_id", "as_of"}),
        "indexed_commit": first.as_of["commit"],
    }
    if stale:
        ranked.as_of.update(commit=COMMIT)
    replay = await handler.handle_code_search(request)
    assert expansion.lookup.await_args.args == (org, ns, key)
    expansion.complete.assert_awaited_once()
    expansion.run.assert_awaited_once()
    expansion.store.assert_called_once()
    assert replay.results == first.results
    assert replay.route == first.route + "+memo"
    assert replay.trace_run_id != first.trace_run_id
    assert replay.as_of["commit"] == ranked.as_of["commit"]
    assert replay.as_of["memo_commit"] == first.as_of["commit"]
    assert replay.as_of["memo_stale"] is stale
    # Counters describe the stored ranking. Timings belong to this call.
    assert replay.retrieval_work["memo_hit"] == replay.retrieval_work["llm_query_expand_calls"] == 1
    assert "stage_ms_query_expand" not in replay.retrieval_work
    assert "query_expand" not in ranked.traces[1]["stage_ms"]


async def test_fresh_search_still_expands_and_respects_the_spending_cap(expansion):
    request = CodeSearchInput(query=QUERY, annotate=False, bodies="none", expand=True, fresh=True)
    await handler.handle_code_search(request)
    assert expansion.run.await_args.kwargs["extra_terms"] == ["process_jobs"]
    expansion.cap.return_value = True
    capped = await handler.handle_code_search(request)
    assert expansion.run.await_args.kwargs["extra_terms"] is None
    assert "llm_query_expand_calls" not in capped.retrieval_work
    expansion.complete.assert_awaited_once()
    expansion.lookup.assert_not_awaited()
    expansion.store.assert_not_called()


@pytest.mark.parametrize("delay", [0, 1])
async def test_the_memo_miss_spends_part_of_the_expansion_deadline(expansion, monkeypatch, delay):
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock()
    monkeypatch.setattr(handler, "time", clock)
    monkeypatch.setattr(handler.code_deadline, "time", clock)
    expansion.lookup.side_effect = lambda *args: clock.advance(delay)
    request = CodeSearchInput(
        query=QUERY,
        annotate=False,
        bodies="none",
        expand=True,
        deadline_ms=handler.MODEL_LEG_MIN_MS + 500,
    )
    result = await handler.handle_code_search(request)
    expansion.lookup.assert_awaited_once()
    if not delay:
        expansion.complete.assert_awaited_once()
        assert expansion.run.await_args.kwargs["extra_terms"] == ["process_jobs"]
        assert not result.partial
        return
    expansion.complete.assert_not_awaited()
    assert expansion.run.await_args.kwargs["extra_terms"] is None
    assert result.partial and "query expansion skipped" in result.partial_reason
    expansion.store.assert_not_called()


async def test_a_cap_reached_during_the_probe_skips_both_models(expansion, monkeypatch):
    from server.code.app.search import rerank

    monkeypatch.setattr(rerank, "_pick_client", lambda *, issue: object() if issue else None)
    request = CodeSearchInput(
        query="job errors when a queue is empty",
        annotate=False,
        bodies="none",
        expand=True,
        rerank="builtin:pick",
    )
    expansion.cap.return_value = True
    first = await handler.handle_code_search(request.model_copy(update={"rerank": "none"}))
    _, _, key, answer = expansion.store.call_args.args
    cached = {
        "payload": answer.model_dump_json(exclude={"trace_run_id", "as_of"}),
        "indexed_commit": first.as_of["commit"],
    }

    def lookup(org, ns, candidate):
        expansion.cap.return_value = True
        return cached if candidate == key else None

    expansion.cap.return_value = False
    expansion.lookup.reset_mock()
    expansion.lookup.side_effect = lookup
    replay = await handler.handle_code_search(request)
    assert [call.args[2] == key for call in expansion.lookup.await_args_list] == [False, True]
    assert replay.route == first.route + "+memo"
    assert replay.results == first.results
    expansion.complete.assert_not_awaited()
    expansion.run.assert_awaited_once()
    expansion.store.assert_called_once()


@pytest.mark.parametrize(
    "previous,requested",
    [
        ({"rerank": "none"}, {"rerank": "builtin:pick"}),
        ({"rerank": "builtin:pick"}, {"rerank": "none"}),
        ({"rerank": "none", "user_id": "first"}, {"rerank": "none", "user_id": "second"}),
    ],
)
async def test_a_shared_ranking_needs_a_usable_replay_cursor(
    expansion, monkeypatch, previous, requested
):
    from server.code.app import search_cursor as paging
    from server.code.app.search import rerank

    monkeypatch.setattr(settings, "code_search_cursor_enabled", True)
    monkeypatch.setattr(rerank, "_pick_client", lambda *, issue: object() if issue else None)
    pools, replies = {}, {}

    def put_pool(org, ns, key, payload, *, indexed_commit, route):
        pools[key] = dict(payload=payload, indexed_commit=indexed_commit)

    async def get_pool(org, ns, key):
        return pools[key]

    def put(org, ns, key, result, *, indexed_commit):
        replies[key] = dict(
            payload=result.model_dump_json(exclude={"trace_run_id", "as_of"}),
            indexed_commit=indexed_commit,
        )

    def get(org, ns, key):
        expansion.cap.return_value = True
        return replies.get(key)

    async def bodies(repo, org, ns, model, entries):
        return [
            dict(chunk_id=e["id"], path=e["path"], content="body", start_line=2, end_line=5)
            for e in entries
        ]

    monkeypatch.setattr(paging, "put_pool", put_pool)
    monkeypatch.setattr(paging, "get_pool", get_pool)
    monkeypatch.setattr(handler, "_page_bodies", bodies)
    expansion.store.side_effect = put
    expansion.lookup.side_effect = get
    request = CodeSearchInput(
        query="job errors when a queue is empty",
        top_k=2,
        embedding_model="m",
        annotate=False,
        bodies="none",
        expand=True,
        rerank="builtin:pick",
    )
    monkeypatch.setattr(handler, "_user_recent_dirs", AsyncMock(return_value=[]))
    expansion.cap.return_value = True
    plain = await handler.handle_code_search(request.model_copy(update=previous))
    assert plain.has_more
    request = request.model_copy(update=requested)
    expansion.cap.return_value = False
    first = await handler.handle_code_search(request)
    decode = Mock(wraps=paging.decode)
    monkeypatch.setattr(paging, "decode", decode)
    replay = await handler.handle_code_search(request)
    decode.assert_called_once()
    assert first.has_more and replay.has_more and replay.route.endswith("+memo")
    page = await handler.handle_code_search(
        request.model_copy(update={"cursor": replay.next_cursor})
    )
    assert [u.unit_id for u in page.results] == ["2", "3"]
    assert replay._pool and first.next_cursor == replay.next_cursor
    expansion.complete.assert_not_awaited()
    assert expansion.run.await_count == 2
    assert all(c.kwargs["rerank_endpoint"] == "none" for c in expansion.run.await_args_list)


async def test_expansion_can_spend_the_budget_for_the_pick(expansion, monkeypatch):
    from server.code.app.search import rerank

    monkeypatch.setattr(rerank, "_pick_client", lambda *, issue: object() if issue else None)
    expansion.cap.side_effect = lambda *a, **kw: bool(expansion.complete.await_count)
    request = CodeSearchInput(
        query="job errors when a queue is empty",
        annotate=False,
        bodies="none",
        expand=True,
        rerank="builtin:pick",
    )
    await handler.handle_code_search(request)
    expansion.complete.assert_awaited_once()
    assert expansion.run.await_args.kwargs["rerank_endpoint"] == "none"
    stored_key = expansion.store.call_args.args[2]
    await handler.handle_code_search(request.model_copy(update={"rerank": "none"}))
    assert expansion.lookup.await_args.args[2] == stored_key


async def test_preview_follows_distinct_ranked_files_and_verifies_lines(ranked):
    out = await preview(top_k=8, token_budget=1500)
    assert [u.unit_id for u in out.results] == ["0", "2", "3"]
    assert [u.score for u in out.results] == [ranked.units[i].score for i in (0, 2, 3)]
    assert ranked.fetched == ["src/a.py", "src/b.py", "src/c.py"]
    assert out.as_of == ranked.as_of and not out.next_cursor and not out.has_more
    assert out.tokens_returned == sum(estimate_unit_tokens(u) for u in out.results) <= 1500
    assert ranked.traces[0]["returned_ids"] == ["0", "2", "3"]
    for u in out.results:
        assert u.body == "2\t    def run(self):\r\n3\t\n4\t\treturn 1\n"
        assert (u.start_line, u.end_line) == (2, 5)
        assert u.granularity == "preview" and not u.elided
        assert "code.read" in u.next and COMMIT in u.next
        assert not u.description
    assert all(u.body == "synthetic" for u in ranked.units)


async def test_mcp_preview_is_discoverable_preserves_budget_and_shows_omissions(ranked):
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_call import _validated_input

    arguments = {"query": QUERY, "bodies": "preview", "token_budget": 500}
    inp = _validated_input(1, OPERATIONS_BY_NAME["code.search"], arguments, "r")
    assert isinstance(inp, CodeSearchInput) and inp.token_budget == 500
    assert not lean_results.search_reply_is_places(arguments)
    ranked.as_of.update(status="lagging", stale=True, lag_commits=4)
    ranked.blobs["src/b.py"] = b"changed file\n"
    answer = await handler.handle_code_search(inp)
    out = lean_results.mcp_op_result("code.search", answer.model_dump(mode="json"), arguments, None)
    first, missing, third = out["results"]
    assert first["body"] == third["body"] == answer.results[0].body
    assert set(first) == {"path", "start_line", "end_line", "body", "next"}
    assert missing["elided"] and not missing.get("body") and missing["next"] == "code.read"
    assert out["as_of"]["stale"] and out["as_of"]["lag_commits"] == 4
    assert 'bodies="auto"' in out["note"]
    assert "next_cursor" not in out and "history" not in out


def test_preview_is_listed_for_agent_code_search():
    from tests.unit.mcp_listing import listed_tools

    for profile in ("standard", "compact", "plugin"):
        operation = listed_tools("coding", profile, code=True)["loom_code_search"]
        assert "file names only" in operation["description"]
        assert "paths" in operation["description"]
        assert "matching lines" in operation["description"]
        field = operation["inputSchema"]["properties"]["bodies"]
        assert "paths" in field["description"] and "paths" in str(field)
        assert "preview" in field["description"] and "preview" in str(field)


@pytest.mark.parametrize(
    "extra", [{"repo_group": "group"}, {"namespaces": ["a", "b"]}, {"cursor": "x"}]
)
def test_preview_rejects_fanout_or_continuation_before_ranking(extra):
    with pytest.raises(ValueError, match="one namespace"):
        CodeSearchInput(query=QUERY, bodies="preview", **extra)


async def test_preview_enforces_scope_and_skips_unsafe_paths_and_duplicate_files(ranked):
    blocked = ["../a", "/src/path.py", "private/nonpublic.py", "src/\0bad.py"]
    ranked.units = [ranked.units[0].model_copy(update={"path": p}) for p in blocked] + ranked.units
    out = await preview(top_k=8)
    assert ranked.fetched == ["src/a.py", "src/b.py", "src/c.py"]
    assert [u.path for u in out.results] == ranked.fetched
    assert not any(path in out.model_dump_json() for path in blocked)


@pytest.mark.parametrize("budget", [1, 150, 274, 400, 10000])
async def test_preview_only_spends_the_budget_on_locations_then_quoted_lines(ranked, budget):
    result = await preview(token_budget=budget)
    assert result.tokens_returned == sum(estimate_unit_tokens(u) for u in result.results) <= budget
    assert len(ranked.fetched) <= len(result.results) <= 3
    if budget == 1:
        assert not result.results and not ranked.fetched
    if budget == 10000:
        assert len(result.results) == 3 and all(u.body for u in result.results)


async def test_preview_reuses_existing_blob_verification_and_preserves_source_coordinates(ranked):
    path = "src/a.py"
    raw = ("# header\n" + ("x" * 145) + "\n    valid\u2028line\n    last").encode()
    ranked.blobs[path] = raw
    ranked.index[path].update(blob_sha=blob_sha(raw), loc=4)
    ranked.units[0].end_line = 4
    result = await preview(top_k=1)
    (unit,) = result.results
    assert unit.body == "3\t    valid\u2028line\n4\t    last"
    assert not unit.elided


async def test_preview_deadline_keeps_pointers_and_stops_before_source_reads(ranked, monkeypatch):
    from server.code.domain.deadline import Budget

    monkeypatch.setattr(Budget, "left_ms", lambda self: 1)
    out = await preview(deadline_ms=200, top_k=1)
    assert out.partial and "preview skipped" in out.partial_reason
    assert not ranked.fetched
    (location,) = out.results
    assert location.elided and location.granularity == "card" and not location.body


async def test_preview_refusal_propagates_but_an_unread_mirror_keeps_locations(ranked, monkeypatch):
    monkeypatch.setattr(read, "present_dir", AsyncMock(return_value=None))
    result = await preview()
    assert all(u.elided and not u.body for u in result.results)
    monkeypatch.setattr(read, "present_dir", AsyncMock(side_effect=PermissionError))
    with pytest.raises(PermissionError):
        await preview()


async def test_preview_skips_unrequested_enrichment(ranked):
    from server.code.app.result_lessons import search_paths

    out = await preview()
    assert not search_paths(CodeSearchInput(query=QUERY, bodies="preview"), out)
    for opt in ({"bodies": "preview", "include_lessons": True}, {"bodies": "auto"}, {}):
        assert search_paths(CodeSearchInput(query=QUERY, **opt), out) == ranked.fetched


async def test_preview_exact_search_uses_one_file_and_no_source_chunk_lookups(monkeypatch):
    from tests.unit.test_code_search_symbol_bodies import SourceRepo, lookup

    repo = SourceRepo("make_url", "def make_url():\n    return 'link'\n")
    raw = b"\n" * 9 + repo.text.encode()
    rows = await repo.symbols_by_name("org", "code-repo", repo.name)
    rows[0]["indexed_commit"] = COMMIT
    monkeypatch.setattr(repo, "symbols_by_name", AsyncMock(return_value=rows))

    async def files(org, ns, paths):
        assert (org, ns, paths) == ("org", "code-repo", [repo.path])
        return {
            repo.path: dict(
                chunk_count=1,
                lang="python",
                index_error="",
                loc=11,
                indexed_commit=COMMIT,
                blob_sha=blob_sha(raw),
            )
        }

    monkeypatch.setattr(repo, "file_rows_for_paths", files, raising=False)
    monkeypatch.setattr(read, "present_dir", AsyncMock(return_value="mirror"))
    _fake_git(monkeypatch, AsyncMock(return_value=raw))
    result = await lookup(repo, bodies="preview")
    assert not repo.reads
    (unit,) = result.units
    assert (
        unit.unit_id == "definition" and unit.body == "10\tdef make_url():\n11\t    return 'link'\n"
    )


@pytest.mark.parametrize("broken", [{"index_error": "parse failed"}, {"loc": 4}])
async def test_preview_retains_only_locations_for_unreliable_index_spans(ranked, broken):
    ranked.index["src/a.py"].update(broken)
    result = await preview()
    assert ranked.fetched == ["src/b.py", "src/c.py"]
    first, *others = result.results
    assert first.elided and not first.body and first.next == "code.read"
    assert all(u.body for u in others)


@pytest.mark.parametrize(
    ("scale", "left", "limit"),
    [(1, None, 0.5), (1.5, None, 0.75), (20, None, 1.0), (2, 850, 0.8), (2, 300, 0.25)],
)
async def test_preview_verification_respects_the_deployment_and_caller_limits(
    ranked, monkeypatch, scale, left, limit
):
    from server.code.domain.deadline import Budget
    from server.core import ch

    observed = []

    async def interrupted(*args, **kwargs):
        observed.append(ch.statement_settings("SELECT 1")["max_execution_time"])
        raise TimeoutError

    monkeypatch.setattr(settings, "latency_budget_multiplier", scale)
    monkeypatch.setattr(read, "fill_verified_ranges", interrupted)
    if left is not None:
        monkeypatch.setattr(Budget, "left_ms", lambda self: left)
    result = await preview(deadline_ms=left)
    assert observed == pytest.approx([limit])
    assert all(u.elided and not u.body for u in result.results)
    if left is not None:
        assert result.partial and "preview cut at the deadline" in result.partial_reason


async def test_preview_does_not_return_a_partially_verified_batch_on_timeout(ranked, monkeypatch):
    async def interrupted(repo, org, ns, spans, **kwargs):
        assert len(spans) == 3 and kwargs["max_source_bytes"] <= 2_000_000
        spans[0].status, spans[0].indexed_commit = "complete", COMMIT
        spans[0].windows = [read.CodeReadWindow(start_line=2, end_line=4, text="a\nb\nc\n")]
        raise TimeoutError

    monkeypatch.setattr(read, "fill_verified_ranges", interrupted)
    result = await preview(deadline_ms=300)
    assert result.partial and "preview" in result.partial_reason
    assert all(u.elided and not u.body for u in result.results)


async def test_read_expands_the_same_location_at_the_preview_revision(ranked, monkeypatch):
    from server.code.api.models_read import CodeReadInput
    from server.core.errors import ValidationError

    monkeypatch.setattr(read, "CodeRepo", handler.CodeRepo)
    monkeypatch.setattr(read, "as_of_watch", handler.as_of_watch)
    monkeypatch.setattr(read, "schedule_code_trace", handler.schedule_code_trace)
    (hit,) = (await preview(top_k=1)).results
    assert hit.next == f"code.read expected_commit={COMMIT}"
    request = CodeReadInput(
        path=hit.path,
        start_line=hit.start_line,
        end_line=hit.end_line,
        expected_commit=hit.next.partition("=")[2],
    )
    (expanded,) = (await read.handle_code_read(request)).results
    assert expanded.windows[0].text == BODY.decode().partition("\n")[2]
    ranked.index[hit.path]["indexed_commit"] = "c" * 40
    with pytest.raises(ValidationError, match="revision"):
        await read.handle_code_read(request)
    assert ranked.fetched == [hit.path, hit.path]


@pytest.mark.parametrize(
    "case", ["prefix", "revision", "extent", "missing", "same", "mixed", "folded"]
)
async def test_exact_preview_respects_request_scope_and_the_ranked_extent(monkeypatch, case):
    from server.code.app.search import preview as preview_module
    from tests.unit.test_code_search_symbol_bodies import SourceRepo, lookup

    repo = SourceRepo("make_url", "def make_url():\n    return 42\n", path="src/internal/data.py")
    rows = await repo.symbols_by_name("org", "code-repo", repo.name)
    if case != "missing":
        rows[0]["indexed_commit"] = "a" * 40 if case == "revision" else COMMIT
    if case in ("mixed", "folded"):
        rows = [
            dict(rows[0], path=f"src/private/data{i}.py", symbol_id=f"excluded{i}")
            for i in range(10)
        ] + rows
    if case == "folded":
        rows[-1]["qualified_name"] = repo.name.upper()
    if case == "extent":
        rows[0]["extent_commit"] = "a" * 40

    async def candidates(org, ns, name, **kwargs):
        if case == "folded" and name == repo.name:
            return rows[:-1]
        return rows

    symbols = AsyncMock(side_effect=candidates)
    monkeypatch.setattr(repo, "symbols_by_name", symbols)
    monkeypatch.setattr(repo, "scope_file_count", AsyncMock(return_value=0), raising=False)
    name = repo.name if case in ("prefix", "same", "mixed") else "unrelated"
    if case == "folded":
        name = repo.name.upper()
    raw = b"\n" * 9 + f"def {name}():\n    return 42\n".encode()
    info = dict(
        indexed_commit=COMMIT,
        blob_sha=blob_sha(raw),
        index_error="",
        lang="python",
        chunk_count=1,
        loc=11,
    )
    files = AsyncMock(return_value={repo.path: info})
    monkeypatch.setattr(repo, "file_rows_for_paths", files, raising=False)
    for module in (read, preview_module):
        monkeypatch.setattr(
            module, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=("src/",))
        )
    monkeypatch.setattr(read, "present_dir", AsyncMock(return_value="mirror"))
    show = AsyncMock(return_value=raw)
    _fake_git(monkeypatch, show)
    prefix = "src/public/" if case == "prefix" else "src/internal/"
    result = await lookup(repo, bodies="preview", path_prefix=prefix, top_k=1)
    if case == "prefix":
        assert not result.units and result.abstain
        assert "under the requested path prefix" in result.abstain_reason
        files.assert_not_awaited()
    else:
        (unit,) = result.units
        if case in ("same", "mixed", "folded"):
            assert unit.path == repo.path
            assert unit.body.startswith(f"10\tdef {name}():")
            assert all(c.kwargs["path_prefix"] == prefix for c in symbols.await_args_list)
            assert COMMIT in unit.next
            return
        assert unit.elided and not unit.body and COMMIT not in unit.next
    show.assert_not_awaited()


@pytest.mark.parametrize("anchor_only", [True, False])
async def test_preview_omits_history_section_charges(ranked, anchor_only):
    from server.code.app.history import HistoryIntent
    from server.code.app.search import history, serve
    from server.code.app.search.state import _SearchState

    result = search.CodeSearchResult()
    state = _SearchState(
        result=result,
        work=result.retrieval_work,
        model="m",
        scope=None,
        constrained=False,
        shape="hybrid",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=False,
        intent=HistoryIntent(kind="number", numbers=[123]),
        history_section={"tokens": 120, "prs": [{"number": 123}], "intent": "number"},
        history_units=ranked.units[:1],
    )
    fields = dict(top_k=1, token_budget=500, bodies="preview")
    if anchor_only:
        await history._serve_history_anchors(handler.CodeRepo(), "org", "ns", state, **fields)
        assert "history section" not in result.calibration_explanation
        assert "tokens=0" in result.score_explanation
    else:
        assert (
            await serve._serve_page(
                handler.CodeRepo(),
                "org",
                "ns",
                state,
                ranked.units,
                track_path="",
                embedder=None,
                **fields,
            )
            == 0
        )
    assert not result.history
    (unit,) = result.units
    assert unit.body and result.tokens_returned == estimate_unit_tokens(unit)


@pytest.mark.parametrize("skip", [0, 1])
async def test_preview_stops_at_the_first_line_that_exceeds_budget(ranked, skip):
    path = "src/a.py"
    raw = b"# header\n" + b"1\n" * skip + b"x" * 144 + b"\n2\n3\n"
    ranked.blobs[path] = raw
    ranked.index[path].update(blob_sha=blob_sha(raw), loc=4 + skip)
    ranked.units[0].end_line = 4
    (full,) = (await preview(top_k=1)).results
    expected = "2\t1\n" if skip else ""
    budget = estimate_unit_tokens(full.model_copy(update={"body": expected + "3\t2\n4\t3\n"}))
    (unit,) = (await preview(top_k=1, token_budget=budget)).results
    assert unit.body == expected
    assert unit.elided == (not expected)


async def test_paths_keeps_first_scoped_hit_per_file_without_reading_content(ranked):
    from server.code.app.result_lessons import search_paths

    for path in ("other.py", "src/e.py", "src/f.py"):
        ranked.units.append(ranked.units[-1].model_copy(update={"path": path, "unit_id": path}))
    args = dict(query=QUERY, bodies="paths", top_k=8, token_budget=500)
    ranked.as_of.update(status="lagging", stale=True, lag_commits=4)
    inp = CodeSearchInput(**args)
    out = await handler.handle_code_search(inp)
    assert [u.unit_id for u in out.results] == ["0", "2", "3", "4", "src/e.py"]
    assert all(u.elided and not u.body and not u.description for u in out.results)
    assert not ranked.fetched and not search_paths(inp, out)
    assert out.tokens_returned == sum(estimate_unit_tokens(u) for u in out.results) <= 500
    assert not lean_results.search_reply_is_places(args)
    reply = lean_results.mcp_op_result("code.search", out.model_dump(mode="json"), args, None)
    assert reply["results"] == [{"path": u.path} for u in out.results]
    assert reply["as_of"]["stale"] and "bodies=auto" in reply["note"]
    assert "next_cursor" not in reply and "history" not in reply


async def test_paths_respects_page_and_token_limits(ranked):
    for top_k, budget, expected in [(2, 500, 1), (4, 1, 0)]:
        out = await handler.handle_code_search(
            CodeSearchInput(query=QUERY, bodies="paths", top_k=top_k, token_budget=budget)
        )
        assert len(out.results) == expected and out.tokens_returned <= budget
        assert not ranked.fetched


@pytest.mark.parametrize(
    "extra", [{"repo_group": "group"}, {"namespaces": ["a", "b"]}, {"cursor": "x"}]
)
def test_paths_rejects_fanout_and_continuation(extra):
    with pytest.raises(ValueError, match="paths needs one namespace"):
        CodeSearchInput(query=QUERY, bodies="paths", **extra)


@pytest.mark.parametrize(("mode", "overlap"), [("paths", True), ("preview", False)])
async def test_local_freshness_overlaps_only_the_file_list(mode, overlap, ranked, monkeypatch):
    cache = TtlCache(30, name="test", maxsize=10)
    monkeypatch.setattr(common, "_AS_OF_CACHE", cache)
    started, finish = asyncio.Event(), asyncio.Event()
    observed = []
    run = search.search

    async def status(repo, org, ns):
        started.set()
        await asyncio.wait_for(finish.wait(), timeout=5)
        block = {**ranked.as_of, "status": "stale", "stale": True}
        cache.put((org, ns), (block, ""))
        return block

    async def ranking(*args, **kwargs):
        # Give an already scheduled state read a turn, without blocking a serial one.
        await asyncio.sleep(0)
        observed.append(started.is_set())
        finish.set()
        return await run(*args, **kwargs)

    monkeypatch.setattr(handler, "as_of_watch", common.as_of_watch)
    monkeypatch.setattr(common.shipments, "begin", AsyncMock(return_value=None))
    monkeypatch.setattr(common, "_local_as_of", status)
    monkeypatch.setattr(search, "search", ranking)
    result = await handler.handle_code_search(CodeSearchInput(query=QUERY, bodies=mode))
    assert observed == [overlap]
    assert result.as_of == {**ranked.as_of, "status": "stale", "stale": True}
    assert result.results


@pytest.mark.parametrize("warm", [True, False])
async def test_paths_respects_a_refresh_while_ranking(warm, ranked, monkeypatch):

    cache = TtlCache(30, name="test", maxsize=10)
    monkeypatch.setattr(common, "_AS_OF_CACHE", cache)
    key = ("org", "ns")
    old = dict(commit="a" * 40, status="fresh", stale=False, lag_commits=0)
    stale = dict(commit="b" * 40, status="stale", stale=True, lag_commits=99)
    if warm:
        cache.put(key, (old, ""))
    started, refreshed = asyncio.Event(), asyncio.Event()
    run = search.search

    async def all_state(org, ns):
        assert (org, ns) == key
        started.set()
        await asyncio.wait_for(refreshed.wait(), timeout=5)
        return {"git_head": {"value": old["commit"]}}

    async def ranking(*args, **kwargs):
        if warm:
            await asyncio.sleep(0)
        else:
            await asyncio.wait_for(started.wait(), timeout=5)
        common.invalidate_index_as_of(*key)
        cache.put(key, (stale, ""))
        refreshed.set()
        return await run(*args, **kwargs)

    monkeypatch.setattr(handler, "CodeRepo", lambda: SimpleNamespace(all_state=all_state))
    monkeypatch.setattr(handler, "as_of_watch", common.as_of_watch)
    monkeypatch.setattr(common.shipments, "begin", AsyncMock(return_value=None))
    monkeypatch.setattr(search, "search", ranking)
    result = await handler.handle_code_search(CodeSearchInput(query=QUERY, bodies="paths"))
    assert cache.get(key) == (stale, "")
    assert result.as_of == stale
    assert result.results


@pytest.mark.parametrize("published", [True, False])
async def test_absent_head_is_read_again_only_after_invalidation(monkeypatch, published):
    cache = TtlCache(30, name="test", maxsize=10)
    monkeypatch.setattr(common, "_AS_OF_CACHE", cache)
    monkeypatch.setattr(common.shipments, "begin", AsyncMock(return_value=None))
    state = AsyncMock(side_effect=[{}, {"git_head": {"value": COMMIT}}])
    across = await common.as_of_watch(SimpleNamespace(all_state=state), "org", "ns", beside=True)
    await asyncio.sleep(0)
    state.assert_awaited_once_with("org", "ns")
    if published:
        common.invalidate_index_as_of("org", "ns")
    block = await across.after()
    assert block.get("commit") == (COMMIT if published else None)
    assert state.await_count == 1 + int(published)


async def test_an_unbounded_preview_starts_a_local_reader_during_search(ranked, monkeypatch):
    start = AsyncMock(return_value=None)
    monkeypatch.setattr(read, "_start_reader", start)
    await handler.handle_code_search(CodeSearchInput(query=QUERY, bodies="paths"))
    await preview(deadline_ms=1000)
    start.assert_not_awaited()
    await preview()
    start.assert_awaited_once_with("org", "ns")


_CALLS = (
    "I make `bus = queue.Bus(['A', 'B'])`. What does `bus.accepts('a')` return? "
    "Which `.value` strings come from `bus.complete('b')`?"
)
_FACTORY = "With `plan = Job({'round': 4})`, what does `plan.run(3.14)` return?"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (_CALLS, True),
        (_CALLS + "  ", True),
        (_CALLS + " Please explain.", False),
        (_CALLS.replace("queue.", "queue.sub."), False),
        (_FACTORY, False),
        (_CALLS.replace("queue.", ""), False),
        (_FACTORY.replace("plan.run", "other.run"), False),
        (_FACTORY.replace("Job(", "Job(("), False),
        (_CALLS.replace("queue.Bus(", "queue.Bus(("), False),
        (_FACTORY.replace("{'round': 4}", "{}"), False),
        (_FACTORY[:-1], False),
        ("x" * 2048 + _CALLS, False),
        (QUERY, False),
    ],
)
def test_only_receiver_examples_that_may_need_a_module_start_a_reader(query, expected, monkeypatch):
    from server.code.app.search import public_import

    cfg = SimpleNamespace(path_prefixes=("",))
    monkeypatch.setattr(public_import, "repo_for_namespace", lambda *_: cfg)
    req = CodeSearchInput(query=query)

    def enabled(mode, offset=0, restricted=False):
        return handler._prepare_reader(req, mode, offset, "org", "ns", restricted=restricted)

    assert enabled("auto") is expected
    assert not enabled("none")
    assert not enabled("paths")
    assert not enabled("auto", 2)
    assert not enabled("auto", restricted=True)
    cfg.indexer = "external"
    assert not enabled("auto")
    cfg.indexer, cfg.path_prefixes = "local", ("pkg/",)
    assert not enabled("auto")


async def test_module_reader_starts_only_on_an_unbounded_unfiltered_search(ranked, monkeypatch):
    from server.code.app.search import public_import
    from server.code.app.search_fanout import FANOUT_MEMBER

    monkeypatch.setattr(settings, "code_search_memo_enabled", False)
    monkeypatch.setattr(settings, "code_risk_annotations", False)
    cfg = SimpleNamespace(path_prefixes=("",))
    monkeypatch.setattr(public_import, "repo_for_namespace", lambda *_: cfg)
    start = AsyncMock(return_value=None)
    monkeypatch.setattr(read, "_start_reader", start)
    rank = search.search

    async def consume_reader(*args, **kwargs):
        # The fixture fills a page in memory without yielding to the reader.
        if reader := kwargs.get("preview_reader"):
            await reader
        return await rank(*args, **kwargs)

    monkeypatch.setattr(search, "search", consume_reader)
    for options in (
        dict(deadline_ms=1000),
        dict(path_prefix="src/"),
        dict(exclude_unit_ids=["x"]),
        dict(langs=["python"]),
        dict(pattern="accepts"),
        dict(path_globs=["src/**"]),
        dict(exclude_globs=["test/**"]),
        dict(focus_paths=["src/queue.py"]),
        dict(track_path="src/queue.py"),
        dict(legs="lexical"),
        dict(legs="vector"),
        dict(kind_prior="structural"),
        dict(allow_source_pick=True),
    ):
        await handler.handle_code_search(CodeSearchInput(query=_CALLS, bodies="auto", **options))
    token = FANOUT_MEMBER.set(True)
    try:
        await handler.handle_code_search(CodeSearchInput(query=_CALLS, bodies="auto"))
    finally:
        FANOUT_MEMBER.reset(token)
    start.assert_not_awaited()
    await handler.handle_code_search(CodeSearchInput(query=_CALLS, bodies="auto"))
    start.assert_awaited_once_with("org", "ns")
