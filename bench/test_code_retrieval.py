"""A frozen question and the same first result in both retrieval modes."""

import asyncio
import json

import pytest

from bench.code_retrieval import main, score, task_from_row


def query_fixture(language):
    suffix = {"python": "py", "cpp": "cc"}[language]
    gold = "cart." + suffix
    root = {
        "id": "cart-" + language,
        "language": language,
        "org": "fixture",
        "namespace": "fixture",
        "repo": "cart-" + language,
        "revision": "a" * 40,
        "tokens": 1000,
        "latency_ms": 5000,
        "gold": [gold],
        "query": "Where does checkout start?",
        "followups": [{"op": "code.symbol", "args": {"name": "checkout"}}],
    }
    root["recorded"] = [
        {
            "op": "code.search",
            "ms": 4,
            "reply": {
                "results": [{"path": "order." + suffix}],
                "as_of": {"stale": False, "commit": root["revision"]},
            },
        },
        {"op": "code.symbol", "ms": 7, "reply": {"definitions": [{"path": gold}]}},
    ]
    return root


def test_static_and_scripted_followup():

    t = query_fixture("python")
    assert score(t, t["recorded"], "static")["rr"] == 0
    assert score(t, t["recorded"], "interactive")["rr"] == 0.5
    t["recorded"][0]["reply"]["as_of"]["stale"] = True
    assert score(t, t["recorded"], "interactive")["state"] == "unverified_revision"


def test_collect_local_api_with_no_server(monkeypatch):
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    import httpx

    from bench.code_retrieval import run_task

    t = query_fixture("cpp")

    def respond(req):
        op = req.url.path.removeprefix("/v1/")
        return httpx.Response(200, json=next(s["reply"] for s in t["recorded"] if s["op"] == op))

    async def run():
        async with httpx.AsyncClient(
            base_url="http://localhost", transport=httpx.MockTransport(respond)
        ) as client:
            return await run_task(client, t)

    assert [s["op"] for s in asyncio.run(run())] == ["code.search", "code.symbol"]


def test_prediction_file_and_summary(tmp_path, capsys):
    tasks = [query_fixture(lang) for lang in ("python", "cpp")]
    manifest = tmp_path / "suite.jsonl"
    manifest.write_text("".join(json.dumps(t) + "\n" for t in tasks))
    for limit in (1, 2):
        out = tmp_path / f"predictions-{limit}.jsonl"
        args = [str(manifest), str(out)]
        if limit == 1:
            args.extend(["--limit", "1"])
        asyncio.run(main(args))
        summary = json.loads(capsys.readouterr().out)
        assert json.loads(out.with_suffix(".summary.json").read_text()) == summary
        assert summary["static"]["first_gold"]["calls_per_hit"] is None
        assert summary["interactive"]["first_gold"]["calls_per_hit"] == 2
        assert summary["static"]["mrr"] == 0
        assert summary["interactive"]["mrr"] == 0.5
        assert summary["interactive"]["p95_ms"] == 11
        assert summary["interactive"]["states"] == {"ok": limit}
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        assert len(rows) == 2 * limit
        assert rows[1]["ranked_files"] == ["order.py", "cart.py"]
        assert rows[1]["recall@1"] == 0 and rows[1]["recall@5"] == 1
        with pytest.raises(FileExistsError):
            asyncio.run(main(args))


def test_patch_gold_uses_only_paths_in_the_pinned_checkout():
    task = query_fixture("cpp")
    patch = (
        "diff --git a/old.cc b/new.cc\n--- a/old.cc\n+++ b/new.cc\n"
        "diff --git a/added b/added\nnew file mode 100644\n"
    )
    task = task_from_row(
        dict(task, instance_id="i", problem_statement="defect", patch=patch, base_commit="b" * 40)
    )
    assert task["gold"] == ["old.cc"]
    assert task["query"] == "defect" and task["revision"] == "b" * 40
    with pytest.raises(ValueError, match="commit"):
        task_from_row(dict(task, base_commit="tip"))


def test_a_late_or_missing_followup_is_counted():
    task = query_fixture("cpp")
    steps = task["recorded"]
    assert score(dict(task, latency_ms=10), steps, "interactive")["state"] == "late"
    assert score(dict(task, tokens=1), steps, "static")["state"] == "oversize"
    assert score(task, steps[:1], "interactive")["state"] == "incomplete"
    steps[-1]["failed"] = True
    failed = score(task, steps, "interactive")
    assert failed["state"] == "failed" and failed["rr"] == 0
    with pytest.raises(ValueError, match="unsupported"):
        task_from_row(dict(task, followups=[{"op": "code.read", "args": {"namespace": "other"}}]))


def test_duplicates_and_unresolved_edges_are_not_extra_hits():
    task = query_fixture("python")
    task["followups"] = [{"op": "code.callers", "args": {"name": "checkout"}}]
    task["recorded"][1] = dict(
        op="code.callers",
        ms=7,
        reply={"edges": [{"path": "order.py"}, {"path": "cart.py", "resolved": False}]},
    )
    result = score(task, task["recorded"], "interactive")
    assert result["ranked_files"] == ["order.py"]
    assert result["rr"] == 0


def test_read_costs_tokens_without_earning_credit_for_the_given_file():
    task = query_fixture("python")
    task["followups"] = [{"op": "code.read", "args": {"path": "cart.py", "start_line": 1}}]
    steps = task["recorded"]
    steps[1] = dict(
        op="code.read",
        ms=5,
        reply={
            "results": [{"path": "cart.py", "status": "complete"}],
            "as_of": {"commit": task["revision"], "stale": False},
        },
    )
    result = score(task, steps, "interactive")
    assert result["state"] == "ok" and result["rr"] == 0
    assert result["first_gold"] is None
    assert result["all_gold"] is None
    assert result["estimated_tokens"] > score(task, steps, "static")["estimated_tokens"]
    steps[1]["reply"]["as_of"]["commit"] = "b" * 40
    assert not score(task, steps, "interactive")["ranked_files"]


@pytest.mark.parametrize(
    "body", [None, {"error": {"message": "Service unavailable due to load, retry later."}}]
)
def test_an_http_error_keeps_the_attempt_in_the_denominator(monkeypatch, body):
    import httpx

    from bench.code_retrieval import run_task

    task = query_fixture("python")
    monkeypatch.delenv("LOOM_API_KEY", raising=False)

    def respond(req):
        assert "gold" not in json.loads(req.content) and "followups" not in json.loads(req.content)
        return httpx.Response(503, json=body) if body else httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(
            base_url="http://localhost", transport=httpx.MockTransport(respond)
        ) as client:
            return await run_task(client, task)

    steps = asyncio.run(run())
    result = score(task, steps, "interactive")
    assert result["state"] == "failed" and result["rr"] == 0 and len(steps) == 1
    assert result["estimated_tokens"] == len(json.dumps(body or {}, separators=(",", ":"))) // 4


def test_degraded_search_is_partial_even_after_a_successful_followup():
    task = query_fixture("python")
    steps = task["recorded"]
    steps[0]["reply"]["degraded"] = ["embedder: query_vector_dropped"]
    for mode in ("static", "interactive"):
        assert score(task, steps, mode)["state"] == "partial"


def test_multi_file_recall_and_partial_results():
    task = query_fixture("python")
    task["gold"].append("extra.py")
    steps = task["recorded"]
    steps[-1]["reply"]["partial"] = True
    result = score(task, steps, "interactive")
    assert result["hit@5"] and result["recall@5"] == 0.5
    assert result["state"] == "partial" and result["latency_ms"] == 11


def test_local_mode_rejects_nonlocal_or_credentialed_servers(tmp_path):
    for url in [
        "https://example.invalid",
        "http://localhost@external.invalid",
        "http://x@localhost",
    ]:
        with pytest.raises(SystemExit):
            asyncio.run(main(["missing.jsonl", str(tmp_path / "out"), "--local", url]))
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("key", ["org", "namespace"])
@pytest.mark.parametrize("value", ["-", "fixture ", " fixture"])
def test_each_scope_has_one_spelling(key, value):
    task = query_fixture("cpp")
    task[key] = value
    with pytest.raises(ValueError, match="explicit scope"):
        task_from_row(task)


@pytest.mark.parametrize("field", ["contexts_partial", "definitions_partial"])
def test_grep_keeps_partial_hits(field):
    task = query_fixture("python")
    task["followups"] = [{"op": "code.grep", "args": {"pattern": "checkout"}}]
    steps = task["recorded"]
    reply = {field: True, "matches": [{"path": "cart.py"}], "as_of": steps[0]["reply"]["as_of"]}
    steps[1] = dict(op="code.grep", ms=2, reply=reply)
    result = score(task, steps, "interactive")
    assert result["state"] == "partial" and result["hit@5"]
    steps[0]["reply"]["epistemic"] = "partial"
    assert score(task, steps, "static")["state"] == "partial"


def test_an_unindexed_scope_is_different_from_a_covered_miss():
    task = query_fixture("python")
    task["followups"] = [
        {"op": "code.grep", "args": {"pattern": "checkout", "path_prefix": "src/"}}
    ]
    steps = task["recorded"]
    reply = {"matches": [], "as_of": steps[0]["reply"]["as_of"]}
    steps[1] = dict(op="code.grep", ms=2, reply=reply)
    assert score(task, steps, "interactive")["state"] == "ok"
    reply["not_covered"] = True
    assert score(task, steps, "interactive")["state"] == "partial"
    steps[0]["reply"].update(abstain=True, abstain_code="not_covered")
    assert score(task, steps, "static")["state"] == "partial"


def ranked_task(**options):
    task = query_fixture("python")
    task["ranking"] = options
    task["recorded"][0]["ranking"] = options.copy()
    return task


@pytest.mark.parametrize("method", ["off", "support", "pagerank", "weighted"])
def test_ranked_first_request_and_receipt(method, monkeypatch):
    import httpx

    from bench.code_retrieval import run_task, summary

    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    paths = ["src/test.py", "src/test.py"]
    task = ranked_task(connectivity=method, focus_paths=paths)

    def respond(req):
        args = json.loads(req.content)
        if req.url.path.endswith("code.symbol"):
            assert "focus_paths" not in args and "connectivity" not in args
            return httpx.Response(200, json=task["recorded"][1]["reply"])
        assert args["fresh"] and args["top_k"] == 10
        assert args["connectivity"] == method and args["focus_paths"] == paths
        work: dict[str, str | int] = {"stage_ms": "private"}
        if method == "off":
            work.update(focus_paths=1, focus_swaps=0)
        else:
            work.update({f"connectivity_{method}": 1, "connectivity_candidates": 3})
        return httpx.Response(200, json=dict(task["recorded"][0]["reply"], retrieval_work=work))

    async def run():
        async with httpx.AsyncClient(
            base_url="http://localhost", transport=httpx.MockTransport(respond)
        ) as client:
            return await run_task(client, task)

    steps = asyncio.run(run())
    for mode in ("static", "interactive"):
        result = score(task, steps, mode)
        receipt = result["ranking"]
        assert receipt["connectivity"] == method
        assert receipt["graph"] == ("off" if method == "off" else "ran")
        expected = "ran" if method == "off" else "unobserved"
        assert receipt["focus"] == expected
        if method == "off":
            assert receipt["work"]["focus_swaps"] == 0
        assert "private" not in json.dumps(receipt) and "src/test.py" not in json.dumps(receipt)
        assert summary([result])["focus_states"] == {expected: 1}


@pytest.mark.parametrize(
    ("work", "expected"),
    [
        ({}, "unobserved"),
        ({"connectivity_partial": 1}, "partial"),
        (
            {"connectivity_support": 1, "connectivity_sampled": 1, "connectivity_partial": 1},
            "sampled",
        ),
        ({"connectivity_support": 1}, "no_candidates"),
        ({"connectivity_support": 1, "connectivity_candidates": 2}, "ran"),
    ],
)
def test_ranking_assignment_does_not_imply_a_complete_walk(work, expected):
    task = ranked_task(connectivity="support", focus_paths=["near.py"])
    steps = task["recorded"]
    steps[0]["reply"]["retrieval_work"] = work
    result = score(task, steps, "static")
    assert result["ranking"]["graph"] == expected
    assert result["ranking"]["focus"] == "unobserved"
    assert result["ranked_files"] == ["order.py"]


def test_replay_requires_matching_assignment_and_counters():
    task = ranked_task(connectivity="support", focus_paths=["near.py"])
    steps = task["recorded"]
    steps[0]["ranking"]["focus_paths"] = ["wrong.py"]
    with pytest.raises(ValueError, match="ranking"):
        score(task, steps, "static")
    del steps[0]["ranking"]
    with pytest.raises(ValueError, match="ranking"):
        score(task, steps, "static")
    steps[0]["ranking"] = task["ranking"]
    for work in (
        {"connectivity_weighted": 1},
        {"focus_paths": 2},
        {"focus_swaps": True},
        {"connectivity_support": 2},
        {
            "connectivity_support": 1,
            "connectivity_candidates": 1,
            "focus_paths": 1,
            "focus_swaps": 0,
        },
    ):
        steps[0]["reply"]["retrieval_work"] = work
        with pytest.raises(ValueError, match="ranking"):
            score(task, steps, "static")


@pytest.mark.parametrize(
    "options",
    [
        {"namespace": "other"},
        {"top_k": 1},
        {"connectivity": "no"},
        {"focus_paths": ["../file"]},
        {"focus_paths": ["a"] * 21},
        None,
        {},
    ],
)
def test_only_the_two_bounded_ranking_settings_are_accepted(options):
    with pytest.raises(ValueError):
        task_from_row(dict(query_fixture("python"), ranking=options))


def test_a_mixed_ranking_summary_is_refused():
    from bench.code_retrieval import summary

    tasks = [ranked_task(connectivity=method) for method in ("off", "pagerank")]
    rows = [score(t, t["recorded"], "static") for t in tasks]
    with pytest.raises(ValueError, match="mixed"):
        summary(rows)


@pytest.mark.parametrize("include_assignment", [True, False])
def test_ranked_followup_cannot_earn_a_hit_in_the_control(include_assignment):
    task = ranked_task(connectivity="off")
    task["followups"] = [{"op": "code.search", "args": {"query": "return a cart"}}]
    steps = task["recorded"]
    steps[1] = {
        "op": "code.search",
        "ms": 2,
        "reply": dict(
            steps[0]["reply"],
            results=[{"path": "cart.py"}],
            retrieval_work={"connectivity_weighted": 1, "connectivity_candidates": 3},
        ),
    }
    if include_assignment:
        steps[1]["ranking"] = {"connectivity": "weighted"}
    assert score(task, steps, "static")["rr"] == 0
    with pytest.raises(ValueError, match="ranking"):
        score(task, steps, "interactive")
    steps[1].pop("ranking", None)
    del steps[1]["reply"]["retrieval_work"]
    assert score(task, steps, "interactive")["rr"] == 0.5


def test_first_correct_request_is_distinct_from_file_rank():
    from bench.code_retrieval import summary

    task = query_fixture("python")
    steps = task["recorded"]
    steps[0]["reply"]["results"].append({"path": "extra.py"})
    result = score(task, steps, "interactive")
    assert result["first_gold_rank"] == 3
    assert result["first_gold"] == {
        "calls": 2,
        "latency_ms": 11,
        "estimated_tokens": result["estimated_tokens"],
    }
    miss = score(task, steps[:1], "interactive")
    assert miss["first_gold"] is None
    assert summary([miss])["first_gold"]["p95_calls"] is None
    group = summary([result, miss])["first_gold"]
    assert group["hits"] == group["misses"] == 1
    assert group["p95_calls"] == 2 and group["p95_ms"] == 11
    assert group["calls_per_hit"] == 3
    assert (
        group["estimated_tokens_per_hit"] == result["estimated_tokens"] + miss["estimated_tokens"]
    )


def test_followup_does_not_charge_a_prior_hit_but_drift_invalidates_it():
    task = query_fixture("python")
    steps = task["recorded"]
    steps[0]["reply"]["results"].append({"path": "cart.py"})
    first = score(task, steps, "static")
    steps[1]["failed"] = True
    failed = score(task, steps, "interactive")
    assert failed["state"] == "failed"
    assert (
        failed["first_gold"]
        == first["first_gold"]
        == {"calls": 1, "latency_ms": 4, "estimated_tokens": first["estimated_tokens"]}
    )
    assert failed["estimated_tokens"] > first["estimated_tokens"]
    steps[1]["failed"] = False
    steps[1]["reply"]["as_of"] = {"commit": "b" * 40, "stale": False}
    changed = score(task, steps, "interactive")
    assert changed["first_gold"] is None and changed["first_gold_rank"] is None


@pytest.mark.parametrize("change", ["late", "oversize", "unresolved", "failed"])
def test_rejected_reply_cannot_supply_a_first_location(change):
    task = query_fixture("python")
    steps = task["recorded"]
    if change == "late":
        task["latency_ms"] = 9
    elif change == "oversize":
        task["tokens"] = score(task, steps, "static")["estimated_tokens"]
    elif change == "unresolved":
        steps[1]["reply"]["definitions"][0]["resolved"] = False
    else:
        steps[1]["failed"] = True
    assert score(task, steps, "interactive")["first_gold"] is None


@pytest.mark.parametrize("reason", ["failed", "late", "oversize"])
def test_rejected_followup_still_discloses_checkout_drift(reason):
    from bench.code_retrieval import summary

    task = query_fixture("python")
    steps = task["recorded"]
    steps[0]["reply"]["results"].append({"path": "cart.py"})
    if reason == "failed":
        steps[1]["failed"] = True
    elif reason == "late":
        task["latency_ms"] = 9
    else:
        task["tokens"] = score(task, steps, "static")["estimated_tokens"]
    assert score(task, steps, "interactive")["first_gold"]["calls"] == 1
    steps[1]["reply"]["as_of"] = {"commit": task["revision"], "stale": False}
    assert score(task, steps, "interactive")["state"] == reason
    for stamp in (
        {"commit": "b" * 40, "stale": False},
        {"commit": task["revision"], "stale": True},
    ):
        steps[1]["reply"]["as_of"] = stamp
        row = score(task, steps, "interactive")
        assert row["state"] == "unverified_revision"
        assert row["first_gold"] is row["all_gold"] is row["first_gold_rank"] is None
        assert summary([row])["first_gold"]["hits"] == 0


def test_summary_collision_stops_before_a_local_request(tmp_path, monkeypatch):
    from bench import code_retrieval

    manifest = tmp_path / "tasks.jsonl"
    manifest.write_text(json.dumps(query_fixture("python")) + "\n")
    predictions = tmp_path / "predictions.jsonl"
    saved = tmp_path / "predictions.summary.json"
    saved.write_text("keep")
    monkeypatch.setattr(code_retrieval, "run_task", lambda *_: pytest.fail("unexpected request"))
    with pytest.raises(FileExistsError):
        asyncio.run(main([str(manifest), str(predictions), "--local", "http://localhost"]))
    assert saved.read_text() == "keep" and not predictions.exists()


def test_completion_charges_the_trace_until_the_last_distinct_expected_file():
    from bench.code_retrieval import summary

    task = query_fixture("python")
    task["gold"] = ["order.py", "cart.py", "order.py"]
    steps = task["recorded"]
    steps[0]["reply"]["results"].extend(
        [{"path": "order.py"}, {"path": "cart.py", "resolved": False}]
    )
    early = score(task, steps, "static")
    complete = score(task, steps, "interactive")
    assert early["first_gold"] == complete["first_gold"]
    assert early["first_gold"]["calls"] == 1
    assert early["all_gold"] is None
    assert complete["all_gold"] == {
        "calls": 2,
        "latency_ms": 11,
        "estimated_tokens": complete["estimated_tokens"],
    }
    miss = summary([early])["all_gold"]
    assert not miss["hits"] and miss["p95_ms"] is miss["calls_per_hit"] is None
    group = summary([early, complete])
    assert group["first_gold"]["hits"] == 2
    assert group["all_gold"]["hits"] == group["all_gold"]["misses"] == 1
    assert group["all_gold"]["p95_calls"] == 2
    assert group["all_gold"]["p95_ms"] == 11
    assert group["all_gold"]["ms_per_hit"] == 15
    assert group["all_gold"]["calls_per_hit"] == 3
    assert group["all_gold"]["estimated_tokens_per_hit"] == (
        complete["estimated_tokens"] + early["estimated_tokens"]
    )


def test_completion_keeps_the_earliest_cover_and_checks_later_revisions():
    task = query_fixture("python")
    task["gold"].append("order.py")
    steps = task["recorded"]
    steps[0]["reply"]["results"].append({"path": "cart.py"})
    steps[0]["reply"]["partial"] = True
    complete = score(task, steps, "interactive")
    assert complete["state"] == "partial"
    assert complete["first_gold"] == complete["all_gold"]
    assert complete["all_gold"]["calls"] == 1
    assert complete["all_gold"]["estimated_tokens"] < complete["estimated_tokens"]
    steps[1]["reply"]["as_of"] = {"stale": False, "commit": "b" * 40}
    invalid = score(task, steps, "interactive")
    assert invalid["state"] == "unverified_revision"
    assert invalid["first_gold"] is invalid["all_gold"] is None


@pytest.mark.parametrize("reason", ["late", "oversize", "failed"])
def test_completion_stops_before_a_rejected_final_file(reason):
    task = query_fixture("python")
    task["gold"].append("order.py")
    steps = task["recorded"]
    first = score(task, steps, "static")
    if reason == "failed":
        steps[1]["failed"] = True
    elif reason == "late":
        task["latency_ms"] = first["latency_ms"]
    else:
        task["tokens"] = first["estimated_tokens"]
    result = score(task, steps, "interactive")
    assert result["state"] == reason
    assert result["first_gold"] == first["first_gold"]
    assert result["all_gold"] is None
