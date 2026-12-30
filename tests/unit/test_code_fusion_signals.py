"""Fusion rank priors: path-noise penalty, stem affinity, file coherence."""

from __future__ import annotations

import logging
from collections import deque

import pytest

from server.code.app.search.priors import (
    _COHERENCE_FRAC,
    _INTENT_HEAD_LEXEMES,
    _NOISE_PENALTY,
    _STEM_BOOST_CAP,
    _apply_fusion_signals,
    _auxiliary_path,
    _auxiliary_penalty,
    _noise_path,
    asks_for_docs,
    asks_for_tests,
)
from server.code.domain.units import CodeUnit
from server.core.diagnostics import public_log
from server.settings import settings
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines

# Plain words of one lexeme each: the text of a question of a chosen length.
_WORDS = [c + v for c in "bdfghjklmn" for v in ("ala", "ele", "ili", "olo", "ulu", "ara")]


def _u(path: str, score: float, symbol: str = "") -> CodeUnit:
    return CodeUnit(path=path, score=score, symbol=symbol)


def test_test_dir_demoted_below_equal_impl() -> None:
    impl = _u("src/Storages/MergeTree/MergeTreeData.cpp", 0.030)
    test = _u("src/Storages/tests/gtest_merge_tree.cpp", 0.030)
    out = _apply_fusion_signals([test, impl], "background merge selection")
    assert out[0].path == impl.path
    assert out[-1].score < impl.score


def test_functional_test_queries_dir_demoted() -> None:
    impl = _u("src/Interpreters/Cache/QueryResultCache.cpp", 0.030)
    sql = _u("tests/queries/0_stateless/02494_query_cache.sql", 0.031)
    out = _apply_fusion_signals([sql, impl], "how is the result cached")
    assert out[0].path == impl.path


def test_noise_penalty_demotes_but_never_drops() -> None:
    test = _u("src/Common/tests/gtest_lru.cpp", 0.030)
    out = _apply_fusion_signals([test], "lru cache eviction")
    assert len(out) == 1
    assert out[0].score > 0


def test_stem_affinity_promotes_matching_path() -> None:
    match = _u("src/Interpreters/Cache/QueryResultCache.cpp", 0.030)
    other = _u("src/Processors/Merges/MergingSortedTransform.cpp", 0.030)
    out = _apply_fusion_signals([other, match], "query result cache eviction")
    assert out[0].path == match.path


def test_stem_boost_is_capped() -> None:
    match = _u("src/Interpreters/Cache/QueryResultCache.cpp", 0.030)
    out = _apply_fusion_signals([match], "query result cache")
    # full overlap: x(1 + cap), plus its own coherence share of max
    ceiling = 0.030 * (1 + _STEM_BOOST_CAP) * (1 + _COHERENCE_FRAC) + 1e-9
    assert out[0].score <= ceiling


def test_coherence_concentrates_multi_chunk_file_on_best() -> None:
    a1 = _u("src/A.cpp", 0.020, symbol="A::f")
    a2 = _u("src/A.cpp", 0.019, symbol="A::g")
    a3 = _u("src/A.cpp", 0.018, symbol="A::h")
    b = _u("src/B.cpp", 0.021, symbol="B::f")
    out = _apply_fusion_signals([b, a1, a2, a3], "zzz qqq")
    # A.cpp's aggregate evidence (0.057) beats B.cpp's single chunk: A's
    # best chunk overtakes; A's OTHER chunks do not.
    assert out[0].symbol == "A::f"
    assert [u.symbol for u in out[1:]][0] == "B::f"


def test_penalised_file_cannot_buy_back_via_chunk_count() -> None:
    impl = _u("src/A.cpp", 0.020, symbol="A::f")
    tests = [_u("src/tests/gtest_a.cpp", 0.020, symbol=f"T::t{i}") for i in range(5)]
    out = _apply_fusion_signals([impl, *tests], "zzz qqq")
    # coherence runs over penalised scores: 5 x (0.020*0.5) = 0.050 sum for
    # the test file vs 0.020 for impl — but the test chunks each sit at
    # 0.010 base, so impl (0.020 + its coherence share) stays on top.
    assert out[0].path == impl.path
    assert _NOISE_PENALTY < 1.0


def test_empty_input_is_noop() -> None:
    assert _apply_fusion_signals([], "anything") == []


def test_ties_keep_fused_order() -> None:
    a = _u("src/X.cpp", 0.030, symbol="X::a")
    b = _u("src/Y.cpp", 0.030, symbol="Y::b")
    out = _apply_fusion_signals([a, b], "zzz qqq")
    # identical scores and no signal deltas beyond symmetric coherence:
    # RRF order survives the stable sort
    assert [u.symbol for u in out] == ["X::a", "Y::b"]


def test_embedded_identifier_extraction_shapes() -> None:
    from server.code.domain.idents import embedded_idents

    got = embedded_idents(
        "how does PipelineExecutor use parse_quota via DB::MergeTreeData::renameTempPart"
    )
    assert {"pipelineexecutor", "parse_quota", "mergetreedata", "renametemppart"} <= got
    # plain English never triggers it
    assert embedded_idents("how does the query cache decide what is cacheable") == frozenset()


def test_embedded_symbol_boosts_owning_unit() -> None:
    owner = _u("src/Processors/Executors/X.cpp", 0.030, symbol="DB::PipelineExecutor::execute")
    other = _u("src/Interpreters/Y.cpp", 0.030, symbol="DB::Context::getSettings")
    out = _apply_fusion_signals(
        [other, owner], "how does PipelineExecutor schedule zzz onto worker threads"
    )
    assert out[0].symbol.endswith("PipelineExecutor::execute")


def test_embedded_symbol_ignores_mere_mentions() -> None:
    # a unit whose SCOPE is unrelated is not boosted even if its body would
    # mention the identifier — the signal reads metadata, not content
    caller = _u("src/A.cpp", 0.030, symbol="DB::Unrelated::run")
    out = _apply_fusion_signals([caller], "what does PipelineExecutor do")
    base = _apply_fusion_signals([caller], "what does zzz qqq do")
    assert out[0].score == base[0].score


def test_test_intent_query_is_not_penalized() -> None:
    """The penalty exists for implementation questions drowned by test
    files — a question ABOUT the tests must not have its best candidates
    halved (on the multilang lane, r@10 goes from 1/5 to 4/5 with the
    penalty skipped for test-intent queries)."""
    harness = _u("tests/clickhouse-test", 0.030)
    impl = _u("src/Interpreters/InterpreterSelectQuery.cpp", 0.030)
    out = _apply_fusion_signals(
        [impl, harness], "how does clickhouse-test schedule tests in parallel"
    )
    by_path = {u.path: u.score for u in out}
    # no demotion under test intent: the harness file's score is not halved
    assert by_path["tests/clickhouse-test"] > 0.030 * _NOISE_PENALTY * 1.5


def test_ci_intent_spares_ci_workflow_paths() -> None:
    hook = _u("ci/jobs/scripts/workflow_hooks/filter_job.py", 0.030)
    out = _apply_fusion_signals([hook], "how does CI skip jobs for changed files")
    assert out[0].score >= 0.030  # never demoted (ci/ isn't noise-dir anyway)


def test_implementation_query_still_demotes_tests() -> None:
    impl = _u("src/Storages/MergeTree/MergeTreeData.cpp", 0.030)
    test = _u("src/Storages/tests/gtest_merge_tree.cpp", 0.030)
    out = _apply_fusion_signals([test, impl], "background merge selection")
    assert out[0].path == impl.path


def test_prose_file_demoted_below_the_source_it_describes() -> None:
    notes = _u("docs/releases/4.2.txt", 0.031)
    impl = _u("django/db/models/query.py", 0.030)
    out = _apply_fusion_signals([notes, impl], "QuerySet.update crashes", prose_penalty=0.25)
    assert out[0].path == impl.path


def test_prose_penalty_skips_documentation_questions() -> None:
    notes = _u("docs/topics/cache.txt", 0.031)
    impl = _u("django/core/cache/backends/base.py", 0.030)
    out = _apply_fusion_signals(
        [notes, impl], "where is the cache documentation", prose_penalty=0.25
    )
    assert out[0].path == notes.path


def _question(lexemes: int, word: str, at: int) -> str:
    """A question of `lexemes` lexemes whose lexeme at index `at` is `word`."""
    words = _WORDS[:lexemes]
    words[at] = word
    return " ".join(words)


def test_a_question_up_to_the_issue_body_length_is_read_whole(monkeypatch) -> None:
    cap = 48  # within the word list, whatever the environment sets
    monkeypatch.setattr(settings, "code_search_query_max_tokens", cap)
    assert asks_for_tests(_question(cap, "tests", cap - 1))
    assert asks_for_docs(_question(cap, "docs", cap - 1))
    assert not asks_for_tests(_question(cap, "docs", cap - 1))


def test_an_issue_body_asks_for_tests_or_docs_only_in_its_opening(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)
    longer = 49
    assert asks_for_tests(_question(longer, "tests", _INTENT_HEAD_LEXEMES - 1))
    assert not asks_for_tests(_question(longer, "tests", _INTENT_HEAD_LEXEMES))
    assert asks_for_docs(_question(longer, "changelog", 0))
    assert not asks_for_docs(_question(longer, "changelog", longer - 1))


def test_every_question_is_read_whole_with_the_long_question_trim_off(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 0)
    assert asks_for_tests(_question(60, "tests", 59))
    assert asks_for_docs(_question(60, "docs", 59))


def test_a_report_that_mentions_a_test_and_a_release_keeps_both_path_penalties() -> None:
    """A pasted report names a test or a release where the fault showed; its fix is
    in source. A long prompt that opens with the request still gets what it asks for."""
    test = _u("tests/migrations/test_writer.py", 0.031)
    notes = _u("docs/releases/4.2.txt", 0.031)
    impl = _u("django/db/migrations/serializer.py", 0.030)
    body = " ".join(_WORDS[:56])
    report = _apply_fusion_signals(
        [test, notes, impl], f"{body} pytest 7.1 after the release", prose_penalty=0.25
    )
    assert report[0].path == impl.path
    request = _apply_fusion_signals(
        [test, notes, impl], f"write tests and docs for {body}", prose_penalty=0.25
    )
    assert request[-1].path == impl.path


def test_prose_paths_are_matched_by_file_not_by_directory_word() -> None:
    from server.code.app.search.priors import is_prose_path

    assert is_prose_path("doc/en/changelog.rst")
    assert is_prose_path("CHANGES")
    assert is_prose_path("README.md")
    assert not is_prose_path("src/Coordination/Changelog.cpp")
    assert not is_prose_path("CMakeLists.txt")
    assert not is_prose_path("docs/conf.py")


def test_prose_penalty_reads_code_search_prose_penalty(monkeypatch) -> None:
    from server.code.app.search.priors import _prose_penalty
    from server.settings import settings

    monkeypatch.setattr(settings, "code_search_prose_penalty", 0.4)
    assert _prose_penalty(eligible=True) == 0.4
    assert _prose_penalty(eligible=False) == 1.0


def test_a_generated_file_ranks_below_an_equal_source_hit(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_generated_globs", "clients/**")
    impl = _u("api/http.py", 0.030)
    client = _u("clients/go/model_request.go", 0.030)
    stub = _u("proto/request.pb.go", 0.030)
    out = _apply_fusion_signals(
        [client, stub, impl], "background merge selection", generated_penalty=0.25
    )
    assert out[0].path == impl.path
    assert all(u.score < out[0].score for u in out[1:])


def test_a_generated_penalty_of_one_changes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_generated_globs", "clients/**")
    units = [_u("clients/go/model_request.go", 0.031), _u("api/http.py", 0.030)]
    plain = _apply_fusion_signals(units, "background merge selection")
    off = _apply_fusion_signals(units, "background merge selection", generated_penalty=1.0)
    assert [(u.path, u.score) for u in off] == [(u.path, u.score) for u in plain]


def test_without_globs_only_the_built_in_shapes_are_generated(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(settings, "code_search_generated_globs", "")
    units = [_u("clients/go/model_request.go", 0.031), _u("api/http.py", 0.030)]
    plain = _apply_fusion_signals(units, "background merge selection")
    demoted = _apply_fusion_signals(units, "background merge selection", generated_penalty=0.25)
    assert [(u.path, u.score) for u in demoted] == [(u.path, u.score) for u in plain]
    assert is_generated_file("proto/request.pb.go")
    assert not is_generated_file("clients/go/model_request.go")


def test_a_glob_the_scope_parser_refuses_is_left_out(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(
        settings, "code_search_generated_globs", "x" * 201 + ",clients/[z-a],clients/**"
    )
    assert is_generated_file("clients/go/model_request.go")
    assert not is_generated_file("api/http.py")


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_refused_glob_met_where_diagnostics_are_not_public_is_logged_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: NotPublic
) -> None:
    """A code search under private work, or later in a marked request, that first compiles
    a value holding a glob the scope parser refuses writes no line: the next ordinary
    search logs it, once."""
    from server.code.app.search import priors

    value = f"gen/**,build/{{{kind}"
    monkeypatch.setattr(settings, "code_search_generated_globs", value)
    monkeypatch.setattr(priors, "_GLOBS_SAID", deque(maxlen=4))
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, priors.logger)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=priors.logger.name):
        with not_public(kind):
            assert priors.is_generated_file("gen/a.go")
        assert lines == []
        assert priors.is_generated_file("gen/a.go")
        assert not priors.is_generated_file("api/http.py")
    assert [r.getMessage() for r in caplog.records] == [
        f"code_search_generated_globs: 'build/{{{kind}' left out: unbalanced braces in glob "
        f"'build/{{{kind}'"
    ]


def test_a_refused_glob_is_logged_once_per_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A value met again after another is not logged again: each of the last four logged
    values is logged once, as the compile cache keeps four."""
    from server.code.app.search import priors

    monkeypatch.setattr(priors, "_GLOBS_SAID", deque(maxlen=4))
    with caplog.at_level(logging.WARNING, logger=priors.logger.name):
        for value in ("once/{a", "once/{b", "once/{a"):
            monkeypatch.setattr(settings, "code_search_generated_globs", value)
            assert not priors.is_generated_file("api/http.py")
    assert [r.getMessage().split(" left out")[0] for r in caplog.records] == [
        "code_search_generated_globs: 'once/{a'",
        "code_search_generated_globs: 'once/{b'",
    ]


def test_a_brace_alternative_in_a_generated_glob_keeps_its_comma(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(settings, "code_search_generated_globs", "clients/{web,mobile}/api.py")
    assert is_generated_file("clients/web/api.py")
    assert is_generated_file("clients/mobile/api.py")
    assert not is_generated_file("clients/desktop/api.py")
    assert not is_generated_file("api/http.py")


def test_globs_around_a_brace_alternative_are_still_listed(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(
        settings, "code_search_generated_globs", "sdk/**, clients/{web,mobile}/api.py ,**/*.gen.go"
    )
    assert is_generated_file("sdk/go/client.go")
    assert is_generated_file("clients/mobile/api.py")
    assert is_generated_file("internal/store/store.gen.go")
    assert not is_generated_file("clients/desktop/api.py")


def test_an_unclosed_brace_swallows_the_rest_and_is_left_out(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(
        settings, "code_search_generated_globs", "clients/{web,mobile/api.py,sdk/**"
    )
    assert not is_generated_file("clients/web/api.py")
    assert not is_generated_file("sdk/go/client.go")


def test_an_unclosed_bracket_does_not_pair_with_a_later_glob(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(settings, "code_search_generated_globs", "gen[x,sdk/**,z]q")
    assert is_generated_file("sdk/go/client.go")
    assert is_generated_file("gen[x")
    assert not is_generated_file("genxq")


def test_a_comma_in_a_character_class_stays_in_its_glob(monkeypatch) -> None:
    from server.code.app.search.priors import is_generated_file

    monkeypatch.setattr(settings, "code_search_generated_globs", "a/[,.]x,sdk/**")
    assert is_generated_file("a/,x")
    assert is_generated_file("a/.x")
    assert is_generated_file("sdk/go/client.go")
    assert not is_generated_file("a/bx")


def test_a_mock_keeps_its_score_on_a_test_question(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_generated_globs", "")
    units = [_u("internal/store/mocks/store.go", 0.030), _u("internal/store/helper.go", 0.029)]
    question = "how is the store mock set up in tests"
    plain = _apply_fusion_signals(units, question)
    demoted = _apply_fusion_signals(units, question, generated_penalty=0.25)
    assert [(u.path, u.score) for u in demoted] == [(u.path, u.score) for u in plain]
    other = _apply_fusion_signals(units, "background merge selection", generated_penalty=0.25)
    assert other[-1].path == "internal/store/mocks/store.go"


def test_generated_penalty_reads_code_search_generated_penalty(monkeypatch) -> None:
    from server.code.app.search.priors import _generated_penalty

    monkeypatch.setattr(settings, "code_search_generated_penalty", 0.4)
    assert _generated_penalty(eligible=True) == 0.4
    assert _generated_penalty(eligible=False) == 1.0


@pytest.mark.parametrize(
    "path",
    [
        "_site/readme/index.html",
        "manual/_site/cache.htm",
        "docs/_build/html/index.html",
        "help/_build/dirhtml/cache/index.html",
    ],
)
def test_published_html_does_not_outrank_the_source_it_describes(path: str) -> None:
    from server.code.app.search.preview import preview_source_path
    from server.code.app.search.priors import is_prose_path

    assert is_prose_path(path)
    assert not preview_source_path(path)
    notes = _u(path, 0.031)
    impl = _u("lib/snapshots.py", 0.030)
    out = _apply_fusion_signals([notes, impl], "updates change a frozen value", prose_penalty=0.25)
    assert out[0].path == impl.path
    out = _apply_fusion_signals([notes, impl], "where is the documentation", prose_penalty=0.25)
    assert out[0].path == notes.path


@pytest.mark.parametrize(
    "path",
    [
        "templates/index.html",
        "site/cache.html",
        "customer_site/cache.htm",
        "src/_site/index.ts",
        "docs/_build/templates/index.html",
        "src/_build/html/cache.js",
        "templates/cache.html.py",
    ],
)
def test_a_template_or_program_is_not_a_published_html_document(path: str) -> None:
    from server.code.app.search.priors import is_prose_path

    assert not is_prose_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "packages/zod/src/v4/core/parse.test.ts",
        "web/src/Button.spec.tsx",
        "web/src/loader.test.mts",
        "web/src/trpc.servertest.ts",
        "web/src/Button.stories.tsx",
        "web/src/grid.test-d.ts",
        "types/test-d/grid.ts",
        "src/__tests__/parse.ts",
        "src/__mocks__/fs.ts",
        "pkg/store_test.go",
        "app/test_models.py",
        "packages/bench/object.ts",
        "crates/parser/benches/parse.rs",
        "src/parse.bench.ts",
    ],
)
def test_a_test_or_bench_file_beside_the_source_is_noise(path: str) -> None:
    assert _noise_path(path)
    source = _u("packages/zod/src/v4/core/schemas.ts", 0.030)
    out = _apply_fusion_signals([_u(path, 0.031), source], "how is input validated")
    assert out[0].path == source.path


@pytest.mark.parametrize(
    "path",
    [
        "src/latest.ts",
        "src/workbench/open.ts",
        "src/specs.ts",
        "src/testing.py",
        "conftest.py",
        "ci/jobs/build.py",
        "contrib/zlib/inflate.c",
        "types/session.d.ts",
        "pkg/client.pyi",
    ],
)
def test_a_path_that_only_resembles_a_test_is_not_noise(path: str) -> None:
    assert not _noise_path(path)


AUXILIARY = [
    ("pnpm-lock.yaml", "which lockfile pins esbuild"),
    ("web/package-lock.json", "where are the dependencies pinned"),
    ("Cargo.lock", "what does the lock file pin"),
    ("go.sum", "what is in go.sum"),
    (".github/workflows/release.yml", "which workflow publishes the package"),
    (".github/actions/setup/action.yml", "how does ci install node"),
    (".gitlab-ci.yml", "how is the release deployed"),
    ("docs/conf.py", "how is the documentation built"),
    ("packages/docs/components/tabs.tsx", "where do the docs render tabs"),
    ("packages/docs-v3/loader.ts", "what does packages/docs-v3/loader.ts do"),
]


@pytest.mark.parametrize("path, asks", AUXILIARY)
def test_an_auxiliary_file_ranks_below_source_unless_asked_for(path: str, asks: str) -> None:
    source = _u("src/core/registry.ts", 0.030)
    ranked = [_u(path, 0.031), source]
    penalty = _auxiliary_penalty(eligible=True)
    told = _apply_fusion_signals(
        ranked, "give me a tour of this codebase", auxiliary_penalty=penalty
    )
    assert told[0].path == source.path
    assert _apply_fusion_signals(ranked, asks, auxiliary_penalty=penalty)[0].path == path


@pytest.mark.parametrize(
    "path",
    [
        "src/docs/render.ts",
        "packages/docs-parser/index.ts",
        "server/lock.py",
        "src/Storages/table.lock.cpp",
        "server/workflows/run.py",
        "docs/guide.md",  # prose: `code_search_prose_penalty` is its one penalty
    ],
)
def test_a_path_that_only_resembles_an_auxiliary_file_is_not_one(path: str) -> None:
    assert not _auxiliary_path(path)


def test_a_search_limited_to_paths_keeps_the_auxiliary_files_score() -> None:
    ranked = [_u("packages/docs/tabs.tsx", 0.031), _u("packages/zod/tabs.ts", 0.030)]
    penalty = _auxiliary_penalty(eligible=False)
    out = _apply_fusion_signals(ranked, "how are tabs rendered", auxiliary_penalty=penalty)
    assert out[0].path == ranked[0].path


@pytest.mark.parametrize(
    "path, asks",
    [
        ("packages/bench/object.ts", "where is the object benchmark"),
        ("src/parse.bench.ts", "what does the parse bench measure"),
        ("benches/parse.rs", "which benches cover parsing"),
        ("src/__mocks__/fs.ts", "how is fs mocked"),
        ("src/Button.stories.tsx", "which stories show the button"),
        ("src/parse.spec.ts", "what does parse.spec.ts cover"),
        ("src/parse.spec.ts", "why does `./src/parse.spec.ts:40` fail?"),
    ],
)
def test_a_question_that_names_a_kind_or_a_file_keeps_its_score(path: str, asks: str) -> None:
    ranked = [_u(path, 0.031), _u("src/core/registry.ts", 0.030)]
    assert _apply_fusion_signals(ranked, asks)[0].path == path


def test_a_file_named_in_a_long_report_or_inside_another_name_is_not_asked_for() -> None:
    source = _u("src/core/registry.ts", 0.030)
    spec = _u("src/a.spec.ts", 0.031)
    assert _apply_fusion_signals([spec, source], "zzz data-a.spec.ts")[0].path == source.path
    report = " ".join(_WORDS[:56]) + " at a.spec.ts"
    assert _apply_fusion_signals([spec, source], report)[0].path == source.path


def test_a_path_in_a_question_names_that_file_and_no_other_of_its_name() -> None:
    # the gap outweighs the boost `src` gets for the words of its path
    source, docs = _u("src/index.ts", 0.030), _u("packages/docs/index.ts", 0.045)
    penalty = _auxiliary_penalty(eligible=True)
    ranked = [docs, source]
    out = _apply_fusion_signals(ranked, "what does src/index.ts do", auxiliary_penalty=penalty)
    assert out[0].path == source.path
    out = _apply_fusion_signals(ranked, "what does docs/index.ts do", auxiliary_penalty=penalty)
    assert out[0].path == docs.path


@pytest.mark.parametrize(
    "query", ["how does the writer lock a file", "where does file.cpp take the lock"]
)
def test_a_question_about_locking_a_file_does_not_ask_for_a_lockfile(query: str) -> None:
    ranked = [_u("pnpm-lock.yaml", 0.031), _u("src/writer.cpp", 0.030)]
    out = _apply_fusion_signals(ranked, query, auxiliary_penalty=0.35)
    assert out[0].path == "src/writer.cpp"


@pytest.mark.parametrize("path", ["Jenkinsfile", "deploy/Jenkinsfile"])
def test_a_workflow_file_without_an_extension_is_named_by_its_name(path: str) -> None:
    ranked = [_u(path, 0.031), _u("src/build.groovy", 0.030)]
    penalty = _auxiliary_penalty(eligible=True)
    for query in ("what does Jenkinsfile do", f"what does `{path}` do?"):
        out = _apply_fusion_signals(ranked, query, auxiliary_penalty=penalty)
        assert out[0].path == path
    out = _apply_fusion_signals(ranked, "what does the build do", auxiliary_penalty=penalty)
    assert out[0].path == "src/build.groovy"


def test_a_plain_word_does_not_name_a_file_without_an_extension() -> None:
    ranked = [_u("bench/run", 0.045), _u("src/loop.ts", 0.030)]
    assert _apply_fusion_signals(ranked, "how does run work")[0].path == "src/loop.ts"
    assert _apply_fusion_signals(ranked, "what does bench/run do")[0].path == "bench/run"
