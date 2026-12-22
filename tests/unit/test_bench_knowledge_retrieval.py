"""bench/knowledge_retrieval.py — the scoring counts a passage once, from its own
document, and every gold passage of the fixture is in its document."""

from __future__ import annotations

import json
import math
from collections import Counter

import pytest

from bench.bench_namespaces import erase_on_exit_sync
from bench.knowledge_retrieval import (
    FIXED_FIELDS,
    FIXTURE,
    QUERY_FIELDS,
    SEARCH_FIELDS,
    Op,
    check_corpus,
    fixture_tag,
    ingest,
    load_fixture,
    main,
    mean_by_kind,
    parse_params,
    read_settings,
    require_real_embedder,
    run_namespace,
    score_query,
    search,
    settings_to_record,
)
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app.writes import chunk_text
from server.memory.api.models_loom_search import SearchInput
from tests.unit._bench_answers import answer_under


def _ingest_chunks(docs: list[dict]) -> dict[str, list]:
    """Each document's chunks as ingest makes them, in the configured windows."""
    return {d["source_uri"]: chunk_text(d["content"]) for d in docs}


# The handbook products: one question asked of each is one cluster.
PRODUCTS = ("harbor", "lantern", "quill", "meridian")

GOLD = [["a.md", "answer one"], ["b.md", "answer two"]]


def _hit(uri: str, content: str) -> dict:
    return {"source_uri": uri, "content": content}


def test_a_hit_counts_only_from_its_document_and_with_its_text() -> None:
    hits = [_hit("b.md", "answer one"), _hit("a.md", "other"), _hit("a.md", "x answer one y")]
    m = score_query(hits, GOLD[:1])
    assert m["recall@1"] == 0.0
    assert m["recall@5"] == 1.0
    assert m["mrr"] == 1 / 3


def test_all_gold_needs_every_passage_and_counts_each_once() -> None:
    hits = [_hit("a.md", "answer one"), _hit("a.md", "answer one again")]
    m = score_query(hits, GOLD)
    assert m["all_gold@10"] == 0.0
    assert m["ndcg@10"] == 1.0 / (1.0 + 1.0 / math.log2(3))
    m = score_query([*hits, _hit("b.md", "answer two")], GOLD)
    assert m["all_gold@10"] == 1.0


def test_one_hit_holding_two_gold_passages_credits_both_at_its_rank() -> None:
    gold = [["a.md", "first"], ["a.md", "second"]]
    m = score_query([_hit("a.md", "first then second")], gold)
    assert m["all_gold@10"] == 1.0
    assert m["ndcg@10"] == 1.0
    # finding both lower never scores above finding both in one chunk at the same rank
    noise = _hit("x.md", "noise")
    together = score_query([noise, _hit("a.md", "first then second")], gold)["ndcg@10"]
    apart = score_query([noise, _hit("a.md", "first"), _hit("a.md", "second")], gold)["ndcg@10"]
    assert together > apart


def test_a_miss_scores_zero() -> None:
    m = score_query([_hit("c.md", "nothing")], GOLD)
    assert m == {
        "recall@1": 0.0,
        "recall@5": 0.0,
        "recall@10": 0.0,
        "all_gold@10": 0.0,
        "mrr": 0.0,
        "ndcg@10": 0.0,
    }


def test_params_take_json_values_or_plain_strings() -> None:
    assert parse_params(["lexical_weight=0.5", "search_mode=semantic", "narrow_spans=true"]) == {
        "lexical_weight": 0.5,
        "search_mode": "semantic",
        "narrow_spans": True,
    }


@pytest.mark.parametrize("field", FIXED_FIELDS)
def test_the_fields_that_define_the_measurement_are_refused(field: str) -> None:
    with pytest.raises(SystemExit, match=f"--param {field} is refused: the harness fixes"):
        parse_params([f"{field}=x"])


def test_every_search_field_is_either_a_knob_or_fixed() -> None:
    """A field added to knowledge.search fails this test until it is named in one list."""
    assert not SEARCH_FIELDS & set(FIXED_FIELDS)
    assert SEARCH_FIELDS | set(FIXED_FIELDS) == set(KnowledgeSearchInput.model_fields)


def test_a_param_without_a_value_is_refused() -> None:
    with pytest.raises(SystemExit, match="needs KEY=VALUE"):
        parse_params(["narrow_spans"])


@pytest.mark.parametrize("field", ["session_id", "explain", "traffic_class"])
def test_a_key_that_is_no_search_field_is_refused(field: str) -> None:
    with pytest.raises(SystemExit, match="not a ranking knob an arm may set"):
        parse_params([f"{field}=x"])


def test_a_named_namespace_is_kept_and_a_made_up_one_is_not() -> None:
    assert run_namespace("knowledge-retrieval-eval") == ("knowledge-retrieval-eval", True)
    fresh, keep = run_namespace(None)
    assert fresh.startswith("knowledge-retrieval-run-") and keep is False
    assert run_namespace(None)[0] != fresh


def test_a_fresh_ingest_is_erased_when_the_run_ends() -> None:
    sent: list[tuple[str, dict]] = []

    def post(path: str, body: dict) -> dict:
        sent.append((path, body))
        return {}

    docs = [{"source_uri": "a.md", "content": "x", "tags": []}]
    fresh, keep = run_namespace(None)
    with erase_on_exit_sync(post, org="o", keep=keep):
        ingest(post, "o", fresh, docs, keep)
    erasures = [body for path, body in sent if path == "/v1/erasure.request"]
    assert len(erasures) == 1 and fresh in json.dumps(erasures[0])


def test_a_named_namespace_needs_the_prefix_and_cannot_be_a_runs_own() -> None:
    with pytest.raises(SystemExit, match="must start with"):
        run_namespace("docs")
    with pytest.raises(SystemExit, match="must start with"):
        run_namespace("knowledge-retrieval-run-1a2b3c4d")


@pytest.mark.parametrize("model", ["", "fake-ngram-1024"])
def test_a_run_without_a_real_embedder_is_refused(model: str) -> None:
    with pytest.raises(SystemExit, match="unknown or fake"):
        require_real_embedder({"embedding_model": model})
    require_real_embedder({"embedding_model": "text-embedding-3-large"})


def test_a_namespace_holding_other_documents_than_the_fixture_is_refused() -> None:
    docs = [{"source_uri": "a.md", "content": "x"}, {"source_uri": "b.md", "content": "y"}]
    tag = fixture_tag(docs)
    first = {"source_uri": "a.md", "tags": [tag], "chunk_count": 1}
    pages = {None: {"rows": [first], "next_cursor": "c"}}
    pages["c"] = {"rows": []}
    with pytest.raises(SystemExit, match="missing 1, extra 0, from another version 0"):
        check_corpus(lambda path, body: pages[body["cursor"]], "o", "n", docs)
    pages["c"] = {"rows": [{"source_uri": "b.md", "tags": [tag], "chunk_count": 2}]}
    assert check_corpus(lambda path, body: pages[body["cursor"]], "o", "n", docs) == 3
    # the same documents from an edited corpus carry another tag
    pages["c"] = {"rows": [{"source_uri": "b.md", "tags": ["fixture:000000000000"]}]}
    with pytest.raises(SystemExit, match="from another version 1"):
        check_corpus(lambda path, body: pages[body["cursor"]], "o", "n", docs)
    # a document an interrupted write left without chunks is not this corpus either
    pages["c"] = {"rows": [{"source_uri": "b.md", "tags": [tag], "chunk_count": 0}]}
    with pytest.raises(SystemExit, match="without chunks 1"):
        check_corpus(lambda path, body: pages[body["cursor"]], "o", "n", docs)
    assert fixture_tag([*docs[:1], {**docs[1], "content": "z"}]) != tag


def test_the_top_similarity_is_reported_per_answerability() -> None:
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"},
        {"id": "b", "query": "z", "gold": [], "kind": "unanswerable", "cluster": "u"},
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.25, "lexical_score": 1.0}
    report = search(lambda path, body: {"results": [hit]}, "o", "n", queries, {})
    assert report["top_similarity"] == {
        "answerable": 0.25,
        "unanswerable": 0.25,
        "no_hits": {"answerable": 0, "unanswerable": 0},
    }
    # an unanswerable query with no hit is counted apart, not averaged as 0
    queries.append({"id": "c", "query": "w", "gold": [], "kind": "unanswerable", "cluster": "u"})
    report = search(
        lambda path, body: {"results": [] if body["query"] == "w" else [hit]}, "o", "n", queries, {}
    )
    assert report["top_similarity"] == {
        "answerable": 0.25,
        "unanswerable": 0.25,
        "no_hits": {"answerable": 0, "unanswerable": 1},
    }
    assert report["metrics"]["all"]["n"] == 1 and report["metrics"]["context"]["mrr"] == 1.0


def test_lexical_fired_counts_the_queries_whose_hits_the_lexical_leg_scored() -> None:
    queries = [
        {"id": i, "query": i, "gold": [["a.md", "y"]], "kind": "context", "cluster": i}
        for i in "pq"
    ]
    scored = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    vector_only = {**scored, "lexical_score": 0.0}
    report = search(
        lambda path, body: {"results": [scored if body["query"] == "p" else vector_only]},
        "o",
        "n",
        queries,
        {},
    )
    assert report["lexical_fired"] == 1


def test_kinds_average_apart_and_together() -> None:
    rows = [
        {"kind": "context", "metrics": {"mrr": 1.0}},
        {"kind": "paraphrase", "metrics": {"mrr": 0.0}},
    ]
    assert mean_by_kind(rows) == {
        "all": {"mrr": 0.5, "n": 2},
        "context": {"mrr": 1.0, "n": 1},
        "paraphrase": {"mrr": 0.0, "n": 1},
    }


def test_a_kept_ingest_registers_as_memory_and_tags_each_upsert() -> None:
    docs = [{"source_uri": "a.md", "content": "x", "tags": ["t"]}]
    sent: list[tuple[str, dict]] = []

    def post(path: str, body: dict) -> dict:
        sent.append((path, body))
        return {}

    ingest(post, "o", "knowledge-retrieval-x", docs, keep=True)
    # a kept namespace registers as memory, so the idle-namespace gc leaves it
    assert sent[0][0] == "/v1/namespace.register" and sent[0][1]["kind"] == "memory"
    upserts = [body for path, body in sent if path == "/v1/knowledge.upsert"]
    assert [u["tags"] for u in upserts] == [["t", fixture_tag(docs)]]


def test_a_lexical_arm_whose_lexical_leg_never_fired_fails() -> None:
    queries = [
        {"id": "q", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    vector_only = {"source_uri": "a.md", "content": "y", "similarity": 0.5}
    with pytest.raises(SystemExit, match="lexical leg never fired"):
        search(lambda path, body: {"results": [vector_only]}, "o", "n", queries, {})
    semantic = {"search_mode": "semantic"}
    report = search(lambda path, body: {"results": [vector_only]}, "o", "n", queries, semantic)
    assert report["metrics"]["all"]["mrr"] == 1.0


def test_a_search_that_finds_nothing_or_ignores_a_param_fails() -> None:
    queries = [
        {"id": "q", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    with pytest.raises(SystemExit, match="was it ingested"):
        search(lambda path, body: {"results": []}, "o", "n", queries, {})
    with pytest.raises(SystemExit, match="ignored"):
        search(
            lambda path, body: {"results": [], "ignored_args": ["serch_mode"]},
            "o",
            "n",
            queries,
            {},
        )


def test_every_gold_passage_is_in_its_document() -> None:
    docs, queries = load_fixture(FIXTURE)
    content = {d["source_uri"]: d["content"] for d in docs}
    assert len(content) == len(docs)
    for q in queries:
        for uri, text in q["gold"]:
            assert content[uri].count(text) == 1, q["id"]
    assert len({q["id"] for q in queries}) == len(queries)


def test_every_gold_passage_lies_inside_one_chunk_at_the_default_size() -> None:
    docs, queries = load_fixture(FIXTURE)
    chunks = _ingest_chunks(docs)
    for q in queries:
        holders = []
        for uri, text in q["gold"]:
            held = [c.idx for c in chunks[uri] if text in c.text]
            assert held, q["id"]
            holders.append((uri, held[0]))
        # each passage of a query in a chunk of its own: nDCG's cap never applies here
        assert len(set(holders)) == len(holders), q["id"]
    assert sum(len(c) for c in chunks.values()) == 97  # one chunk per non-empty section


@pytest.mark.parametrize("phase", ["ingest", "search"])
def test_one_phase_alone_needs_a_named_namespace(monkeypatch, phase: str) -> None:
    monkeypatch.setattr("sys.argv", ["knowledge_retrieval.py", "--phase", phase])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 2  # argparse's usage error, before any request


@pytest.mark.parametrize(
    ("reranked_by", "why"),
    [("builtin:openai", None), ("", "which was applied to no answer: it did not run$")],
    ids=["default-applied", "default-applied-to-no-answer"],
)
def test_a_search_query_run_records_the_default_reranker_and_is_held_to_it(
    monkeypatch, tmp_path, reranked_by: str, why: str | None
) -> None:
    """Fails when `main` writes a `search.query` report without the default reranker it
    read, or does not hand that default to the search, so a run whose answers no
    reranker was applied to under a recorded `builtin:openai` writes a report."""
    import httpx

    docs, queries = load_fixture(FIXTURE)
    hit = {
        "source_uri": docs[0]["source_uri"],
        "content": "x",
        "similarity": 0.5,
        "lexical_score": 1.0,
    }
    served = answer_under([hit], reranked_by, query=True)

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/health":
            return httpx.Response(200, json={"embedding_model": "m", "embedding_dim_probed": 8})
        if path == "/v1/knowledge.list":
            tag = fixture_tag(docs)
            rows = [{"source_uri": d["source_uri"], "tags": [tag], "chunk_count": 1} for d in docs]
            return httpx.Response(200, json={"rows": rows})
        if path == "/v1/admin/settings.list":
            row = {"name": "knowledge_search_rerank_default", "value": "builtin:openai"}
            return httpx.Response(200, json={"settings": [row]})
        assert path == "/v1/search.query", path
        return httpx.Response(200, json=served)

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer), **kw)
    )
    out = tmp_path / "report.json"
    argv = ["--base-url", "http://loom.test", "--phase", "search"]
    argv += ["--namespace", "knowledge-retrieval-x", "--op", "search.query"]
    monkeypatch.setattr("sys.argv", ["knowledge_retrieval.py", *argv, "--out", str(out)])
    if why:
        with pytest.raises(SystemExit, match=why):
            main()
        return
    assert main() == 0
    report = json.loads(out.read_text())
    assert report["settings"] == {"knowledge_search_rerank_default": "builtin:openai"}
    assert report["reranked"] == len(queries)


def test_the_clusters_are_exactly_the_groups_whose_results_move_together() -> None:
    """One question asked of each product is one group, every set of queries sharing a
    gold chunk is one group, and the groups merge transitively: the fixture's clusters
    are that partition, no coarser and no finer."""
    docs, queries = load_fixture(FIXTURE)
    chunks = _ingest_chunks(docs)
    group = {q["id"]: {q["id"]} for q in queries}

    def join(a: str, b: str) -> None:
        merged = group[a] | group[b]
        for member in merged:
            group[member] = merged

    first_of: dict[object, str] = {}
    for q in queries:
        product, _, question = q["id"].partition("-")
        keys: list[object] = [("question", question)] if product in PRODUCTS else []
        for uri, text in q["gold"]:
            keys.append((uri, next(c.idx for c in chunks[uri] if text in c.text)))
        for key in keys:
            join(q["id"], first_of.setdefault(key, q["id"]))
    by_cluster: dict[str, set[str]] = {}
    for q in queries:
        by_cluster.setdefault(q["cluster"], set()).add(q["id"])
    assert sorted(map(sorted, by_cluster.values())) == sorted(
        {frozenset(g): sorted(g) for g in group.values()}.values()
    )


def test_the_corpus_check_returns_the_chunk_count_the_run_measured() -> None:
    docs = [{"source_uri": "a.md", "content": "x"}]
    row = {"source_uri": "a.md", "tags": [fixture_tag(docs)], "chunk_count": 3}
    assert check_corpus(lambda path, body: {"rows": [row]}, "o", "n", docs) == 3


@pytest.mark.parametrize(
    ("rerank", "in_force", "reranked", "why"),
    [
        ("none", {"": 3}, 0, None),
        (
            "none",
            {"builtin:openai": 3},
            3,
            "^a reranker was applied to 3 of the answers, though the arm names none$",
        ),
        (
            "none",
            {"": 2, "builtin:openai": 1},
            0,
            r"^answers ran under \{'builtin:openai': 1\}, though the arm names 'none'$",
        ),
        (
            "builtin:openai",
            {"": 1},
            0,
            "names 'builtin:openai', which was applied to no answer: it did not run$",
        ),
        (
            "builtin:openai",
            {"builtin:openai": 2},
            0,
            "names 'builtin:openai', which was applied to no answer: it did not run$",
        ),
        ("builtin:openai", {"builtin:openai": 2}, 1, None),
        (
            "builtin:openai",
            {"builtin:openai": 2, "builtin:cohere": 1},
            3,
            r"^answers ran under \{'builtin:cohere': 1\}, though the arm names 'builtin:openai'$",
        ),
        (
            "builtin:openai",
            {"builtin:openai": 1, "": 1},
            1,
            r"^answers ran under \{'none': 1\}, though the arm names 'builtin:openai'$",
        ),
    ],
    ids=[
        "baseline",
        "baseline-reranked",
        "baseline-under-a-skipped-reranker",
        "rerank-not-in-force",
        "rerank-skipped-on-every-answer",
        "rerank-ran-once-skipped-once",
        "another-ran",
        "one-under-none",
    ],
)
def test_an_arm_whose_reranker_did_not_run_as_it_says_fails(
    rerank: str, in_force: dict[str, int], reranked: int, why: str | None
) -> None:
    """Fails when an arm passes though a named reranker was applied to no answer (not in
    force, or skipped on every one), a reranker was applied under `none`, or an answer ran
    under another reranker than the one the arm names or under none; or when a reranker
    applied to one answer and skipped on another fails it."""
    from bench.knowledge_retrieval import check_reranked

    if why:
        with pytest.raises(SystemExit, match=why):
            check_reranked(rerank, Counter(in_force), reranked)
    else:
        check_reranked(rerank, Counter(in_force), reranked)


def test_an_arm_that_leaves_rerank_out_pins_none() -> None:
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    sent: list[dict] = []
    plain = answer_under([hit])
    report = search(lambda path, body: sent.append(body) or plain, "o", "n", queries, {})
    assert sent[0]["rerank"] == "none" and report["params"] == {"rerank": "none"}
    # a deployment default that reranks anyway fails the baseline
    answer = answer_under([hit], "builtin:openai")
    with pytest.raises(SystemExit, match="names none"):
        search(lambda path, body: answer, "o", "n", queries, {})


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
def test_a_reranked_answer_whose_leg_names_no_reranker_fails(op: str) -> None:
    """Fails when a reranked answer whose knowledge leg of coverage names no reranker in
    force is read as an answer under none: the server does not report what the arm is
    checked against, so every rerank arm would fail as if its answers ran under none."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    answer = answer_under([hit], query=op == "search.query")
    section = answer["knowledge"] if op == "search.query" else answer
    section["reranked_by"] = "builtin:openai"
    with pytest.raises(SystemExit, match="^an answer was reranked by 'builtin:openai', though"):
        search(lambda path, body: answer, "o", "n", queries, {"rerank": "builtin:openai"}, op)


def test_a_recorded_setting_is_the_value_in_force_of_that_name_alone() -> None:
    """Fails when a report records the value of another setting the name prefixes, or
    records nothing for a setting the server lacks instead of refusing the run."""
    asked: list[tuple[str, dict]] = []

    def post(path: str, body: dict) -> dict:
        asked.append((path, body))
        rows = [
            {"name": "search_fusion_weights", "value": '{"lexical": 1.2}'},
            {"name": "search_fusion_weights_extra", "value": "x"},
        ]
        return {"settings": [r for r in rows if r["name"].startswith(body["prefix"])]}

    assert read_settings(post, []) == {}
    assert read_settings(post, ["search_fusion_weights"]) == {
        "search_fusion_weights": '{"lexical": 1.2}'
    }
    assert asked == [("/v1/admin/settings.list", {"prefix": "search_fusion_weights"})]
    with pytest.raises(SystemExit, match="search_fusion_rrf_k"):
        read_settings(post, ["search_fusion_rrf_k"])


def test_a_search_query_report_records_the_default_reranker_unasked() -> None:
    """Fails when a `search.query` arm, which the deployment's default reranker ranks when
    it leaves `rerank` out, can write a report that does not record that reranker, so the gate
    could pair two arms whose reranker changed; or when a `knowledge.search` arm, which
    pins its reranker, reads a setting it was not asked for."""
    rerank, weights = "knowledge_search_rerank_default", "search_fusion_weights"
    assert settings_to_record([], "search.query") == [rerank]
    assert settings_to_record([weights, rerank], "search.query") == [weights, rerank]
    assert settings_to_record([], "knowledge.search") == []
    assert settings_to_record([weights], "knowledge.search") == [weights]


def test_a_search_query_arm_sets_only_the_knobs_that_op_takes() -> None:
    """Fails when an arm through `search.query` may set a field that op does not take,
    which it would name in `ignored_args` after the run started, or may not set its
    similarity floor, the literal passes or the knowledge options it shares with
    `knowledge.search`."""
    assert QUERY_FIELDS <= set(SearchInput.model_fields) - set(FIXED_FIELDS)
    assert {"literal", "min_similarity"} <= QUERY_FIELDS
    assert parse_params(["literal=off", "min_similarity=0"], "search.query") == {
        "literal": "off",
        "min_similarity": 0,
    }
    # `search.query` takes the knowledge options of `knowledge.search`, so an arm may set
    # them on either op; a field that ranks nothing is refused.
    assert parse_params(["search_mode=lexical", "rerank=none"], "search.query") == {
        "search_mode": "lexical",
        "rerank": "none",
    }
    with pytest.raises(SystemExit, match="not a ranking knob an arm may set on search"):
        parse_params(["sections=x"], "search.query")
    with pytest.raises(SystemExit, match="the harness fixes"):
        parse_params(["top_k=3"], "search.query")
    with pytest.raises(SystemExit, match="not a ranking knob an arm may set on knowledge"):
        parse_params(["min_similarity=0"])


def test_a_search_query_arm_scores_the_knowledge_section_it_asks_for_alone() -> None:
    """Fails when an arm through `search.query` asks for other sections, sends a field
    that op does not take or a reranker it does not name, scores anything but the
    knowledge section's hits, or, with no default reranker recorded, holds a reranked
    answer against it."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    answer = {**answer_under([hit], "builtin:openai", query=True), "memory": {}}
    sent: list[tuple[str, dict]] = []
    report = search(
        lambda path, body: sent.append((path, body)) or answer,
        "o",
        "n",
        queries,
        {"literal": "off"},
        "search.query",
    )
    ((path, body),) = sent
    assert path == "/v1/search.query" and body["sections"] == ["knowledge"]
    assert set(body) <= set(SearchInput.model_fields)
    assert "rerank" not in body and body["literal"] == "off"
    assert report["params"] == {"literal": "off"} and report["reranked"] == 1
    assert report["metrics"]["all"]["mrr"] == 1.0


@pytest.mark.parametrize(
    ("named", "reranked_by", "why"),
    [
        ("builtin:openai", "builtin:openai", None),
        ("none", "", None),
        (
            "builtin:openai",
            "",
            "the arm names 'builtin:openai', which was applied to no answer: it did not run",
        ),
        ("none", "builtin:openai", "names none"),
    ],
    ids=["rerank-ran", "baseline", "rerank-not-in-force", "baseline-reranked"],
)
def test_a_search_query_arm_that_names_a_reranker_is_held_to_it(
    named: str, reranked_by: str, why: str | None
) -> None:
    """Fails when a `search.query` arm that names a reranker, or names none to turn the
    default off, does not send it, or writes a report though its answers' knowledge
    sections say otherwise, or writes none though they agree."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    answer = answer_under([hit], reranked_by, query=True)
    sent: list[dict] = []

    def run() -> dict:
        return search(
            lambda path, body: sent.append(body) or answer,
            "o",
            "n",
            queries,
            {"rerank": named},
            "search.query",
        )

    if why:
        with pytest.raises(SystemExit, match=why):
            run()
        return
    report = run()
    assert sent[0]["rerank"] == named and report["params"] == {"rerank": named}
    assert report["reranked"] == int(bool(reranked_by))


@pytest.mark.parametrize(
    ("default", "reranked_by", "why"),
    [
        ("builtin:openai", "builtin:openai", None),
        ("builtin:openai ", "builtin:openai", None),
        ("", "", None),
        ("none", "", None),
        (" none", "", None),
        (
            "builtin:openai",
            "",
            "knowledge_search_rerank_default names 'builtin:openai', which was applied to no"
            " answer: it did not run",
        ),
        ("", "builtin:openai", "knowledge_search_rerank_default names none"),
        ("none ", "builtin:openai", "knowledge_search_rerank_default names none"),
        (
            "builtin:openai",
            "builtin:cohere",
            r"^answers ran under \{'builtin:cohere': 1\}, though knowledge_search_rerank_default"
            " names 'builtin:openai'$",
        ),
    ],
    ids=[
        "default-ran",
        "padded-default-ran",
        "unset",
        "set-none",
        "padded-none",
        "default-not-in-force",
        "unset-reranked",
        "padded-none-reranked",
        "another-ran",
    ],
)
def test_a_search_query_arm_that_leaves_rerank_out_is_held_to_the_recorded_default(
    default: str, reranked_by: str, why: str | None
) -> None:
    """Fails when a `search.query` arm that leaves `rerank` out writes a report though its
    answers disagree with the default reranker the run recorded: a default the server
    refused, or did not consult on a read that may call no model, ran as no reranker, so
    an arm of `knowledge_search_rerank_default` would compare two runs of none; an answer
    under another reranker ran at another default."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    answer = answer_under([hit], reranked_by, query=True)

    def run() -> dict:
        return search(
            lambda path, body: answer, "o", "n", queries, {}, "search.query", rerank_default=default
        )

    if why:
        with pytest.raises(SystemExit, match=why):
            run()
        return
    assert run()["reranked"] == int(bool(reranked_by))


@pytest.mark.parametrize(
    ("second", "state", "served"),
    [
        ("builtin:cohere", "applied", "builtin:cohere"),
        ("builtin:cohere", "skipped", "builtin:cohere"),
        ("", "applied", "none"),
        ("builtin:openai", "skipped", None),
    ],
    ids=["another-reranked", "another-skipped", "none", "the-default-skipped"],
)
def test_a_search_query_run_is_held_to_the_recorded_default_on_every_answer(
    second: str, state: str, served: str | None
) -> None:
    """Fails when a `search.query` run passes though one answer ran under the recorded
    default reranker and another under the previous default, as a replica that has not
    yet read the change answers: another reranker, applied or skipped, or none at all.
    The gate would judge the mixed run as the recorded default's arm. A second answer the
    default was skipped on (too few hits, a timeout) ran under it and passes."""
    queries = [
        {"id": i, "query": i, "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
        for i in ("a", "b")
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    by_query = {
        "a": answer_under([hit], "builtin:openai", query=True),
        "b": answer_under([hit], second, state, query=True),
    }

    def run() -> dict:
        def post(path: str, body: dict) -> dict:
            return by_query[body["query"]]

        return search(post, "o", "n", queries, {}, "search.query", rerank_default="builtin:openai")

    if served is None:
        assert run()["reranked"] == 1
        return
    with pytest.raises(
        SystemExit,
        match=rf"^answers ran under \{{'{served}': 1\}}, though knowledge_search_rerank_default"
        " names 'builtin:openai'$",
    ):
        run()


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
def test_an_answer_that_served_a_sent_field_otherwise_fails_the_run(op: Op) -> None:
    """Fails when an arm writes a report though the answer's `applied` says the server
    served a field the arm sent otherwise: `rewrite: "on"` on a deployment that turned the
    leg off ran as the baseline. On `search.query` the knowledge section's entries come in
    the top-level `applied`. An entry for a field the arm did not send passes: on
    `search.query`, `literal`, whose default there is `auto`, served off under one search
    mode; on `knowledge.search`, where no field the harness leaves out draws an entry, a
    `lifecycle` entry, which names its factor even when served as asked."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}

    def answer(applied: dict) -> dict:
        if op == "search.query":
            return {"knowledge": {"results": [hit]}, "applied": [applied]}
        return {"results": [hit], "applied": [applied]}

    off = answer({"field": "rewrite", "requested": "on", "served": "off"})
    with pytest.raises(SystemExit, match="served .*rewrite.* otherwise than sent"):
        search(lambda path, body: off, "o", "n", queries, {"rewrite": "on"}, op)
    own = answer(
        {"field": "literal", "requested": "auto", "served": "off"}
        if op == "search.query"
        else {
            "field": "lifecycle",
            "requested": "down_rank",
            "served": 0.5,
            "setting": "search_archived_down_rank_factor",
        }
    )
    report = search(lambda path, body: own, "o", "n", queries, {"search_mode": "semantic"}, op)
    assert report["params"]["search_mode"] == "semantic"


@pytest.mark.parametrize(("reranked_by", "fails"), [("", False), ("builtin:openai", True)])
def test_a_knowledge_search_arm_is_held_to_the_rerank_it_sent_whatever_the_default(
    reranked_by: str, fails: bool
) -> None:
    """Fails when a `knowledge.search` run that records the default reranker
    (`--setting knowledge_search_rerank_default`) is held to that default: it sends
    `rerank`, `none` when the arm leaves it out, so its answers answer to what it sent."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    answer = answer_under([hit], reranked_by)

    def run() -> dict:
        return search(
            lambda path, body: answer, "o", "n", queries, {}, rerank_default="builtin:openai"
        )

    if fails:
        with pytest.raises(SystemExit, match="though the arm names none"):
            run()
        return
    assert run()["params"] == {"rerank": "none"}


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
def test_an_arm_may_not_send_an_empty_reranker(op: str) -> None:
    """Fails when an arm may send a `rerank` that names nothing: the server reads it as
    its default, which no `knowledge.search` arm runs with, and a report would hold the arm
    to a reranker it never named. A value is stripped first, as the server reads it."""
    for value in ("rerank=", 'rerank=""', "rerank=null", "rerank= ", 'rerank=" "'):
        with pytest.raises(SystemExit, match="rerank is refused: name a reranker or none"):
            parse_params([value], op)
    # A value JSON reads as no string is no reranker's name either.
    for value in ("rerank=true", "rerank=1", "rerank=[]"):
        with pytest.raises(SystemExit, match="rerank is refused: name a reranker or none"):
            parse_params([value], op)
    assert parse_params(["rerank=none"], op) == {"rerank": "none"}
    assert parse_params(["rerank= none"], op) == {"rerank": "none"}


@pytest.mark.parametrize(
    "section",
    [
        {"error": "timeout", "results": []},
        {"results": [], "cut_off": "deadline"},
        {"results": [], "skipped": "sections"},
    ],
    ids=["error", "cut-off", "skipped"],
)
def test_a_knowledge_section_that_was_not_searched_fails_the_run(section: dict) -> None:
    """Fails when a query whose knowledge section failed, ran out of time or was skipped
    is scored as a miss instead of stopping the run."""
    queries = [
        {"id": "a", "query": "x", "gold": [["a.md", "y"]], "kind": "context", "cluster": "c"}
    ]
    with pytest.raises(SystemExit, match="not searched"):
        search(lambda path, body: {"knowledge": section}, "o", "n", queries, {}, "search.query")


def _answer(op: str, hits: list[dict], literal: str | None) -> dict:
    """An answer of `op` holding `hits`, whose knowledge leg reads `literal`."""
    leg = {"leg": "knowledge", "state": "searched", **({"literal": literal} if literal else {})}
    coverage = {"legs": [{"leg": "memory", "state": "skipped"}, leg]}
    if op == "search.query":
        return {"knowledge": {"results": hits}, "coverage": coverage}
    return {"results": hits, "coverage": coverage}


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
def test_literal_ran_counts_the_queries_whose_passes_ran_and_a_failed_pass_fails(op: str) -> None:
    """Fails when the report does not count the queries whose literal passes ran, as the
    knowledge leg of the answer's full coverage names them, or scores a query whose
    passes failed as a ranking without them."""
    queries = [
        {"id": q, "query": q, "gold": [["a.md", "y"]], "kind": "context", "cluster": q}
        for q in ("first", "none", "no-identifier")
    ]
    hit = {"source_uri": "a.md", "content": "y", "similarity": 0.5, "lexical_score": 1.0}
    passes = {"first": "first", "none": "none", "no-identifier": None}
    sent: list[dict] = []

    def post(path: str, body: dict) -> dict:
        sent.append(body)
        return _answer(op, [hit], passes[body["query"]])

    report = search(post, "o", "n", queries, {"literal": "auto"}, op)
    assert report["literal_ran"] == 2 and {b["coverage"] for b in sent} == {"full"}
    with pytest.raises(SystemExit, match="literal passes failed"):
        search(lambda path, body: _answer(op, [hit], "dropped"), "o", "n", queries, {}, op)
