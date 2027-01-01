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
    asks_for_docs,
    asks_for_implementation,
    asks_for_tests,
    preview_caller_boost_allowed,
)
from server.code.domain.units import CodeUnit, budget_units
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
    assert out[0].score >= 0.030  # the question names CI, so the workflow is not demoted


@pytest.mark.parametrize(
    "query",
    [
        "[CI crash] Parser aborts when opening an empty archive",
        "Uploads retry locally but stop in CI. Which delay does the client use?",
    ],
)
def test_a_report_can_name_ci_as_the_setting(query: str) -> None:
    test = _u("tests/transport.py", 0.031)
    impl = _u("src/transport.py", 0.030)
    assert asks_for_implementation(query)
    assert not preview_caller_boost_allowed(query, None)
    assert _apply_fusion_signals([test, impl], query)[0].path == impl.path


def test_ci_in_the_title_of_a_long_report_keeps_the_head_rule(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 4)
    query = "[CI crash] Client stops during a large upload"
    assert asks_for_tests(query)
    assert not asks_for_implementation(query)
    assert not preview_caller_boost_allowed(query, None)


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


def test_a_documentation_word_only_inside_a_link_does_not_ask_for_docs(monkeypatch) -> None:
    """A link titled docs cites a page. The word asks for documentation when the
    report writes it in prose."""
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)
    filler = " ".join(_WORDS[:40])
    linked = (
        "Removing a default header of a session "
        "[The docs](http://docs.example.org/en/latest/user/advanced/) say none " + filler
    )
    assert not asks_for_docs(linked)
    notes = _u("docs/user/advanced.rst", 0.031)
    impl = _u("requests/sessions.py", 0.030)
    out = _apply_fusion_signals([notes, impl], linked, prose_penalty=0.25)
    assert out[0].path == impl.path
    prose = "Read the documentation for the session header " + filler
    assert asks_for_docs(prose)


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


def test_naming_a_source_file_still_demotes_a_root_test_module() -> None:
    test = _u("test_requests.py", 0.040)
    impl = _u("requests/sessions.py", 0.030)
    query = "Unicode method names raise UnicodeDecodeError in requests/sessions.py"
    assert not asks_for_tests(query)
    assert not asks_for_implementation(query)
    assert _apply_fusion_signals([test, impl], query)[0].path == impl.path


def test_a_traceback_names_the_test_script_and_the_source(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)
    test = _u("test_requests.py", 0.040)
    impl = _u("requests/sessions.py", 0.030)
    report = " ".join(_WORDS[:50]) + '\n  File "test_requests.py", line 7'
    assert _apply_fusion_signals([test, impl], report)[0].path == test.path
    report += '\n  File "requests/sessions.py", line 42'
    assert _apply_fusion_signals([test, impl], report)[0].path == impl.path
    assert _apply_fusion_signals([test, impl], "show tests for " + report)[0].path == test.path


@pytest.mark.parametrize(
    "query",
    [
        "Where is the documentation for src/string.ts?",
        "How does src/string.spec.ts read package-lock.json?",
        "Does src/string.spec.ts match intro.mdx?",
        "Why does src/string.spec.ts write logs/output.log?",
    ],
)
def test_a_docs_request_or_an_auxiliary_file_keeps_the_test_rank(query: str) -> None:
    test = _u("src/string.spec.ts", 0.040)
    impl = _u("src/string.ts", 0.030)
    assert _apply_fusion_signals([test, impl], query)[0].path == test.path


def test_a_constrained_search_keeps_the_usual_example_penalty() -> None:
    example = _u("examples/send.py", 0.040)
    impl = _u("src/send.py", 0.030)
    out = _apply_fusion_signals([example, impl], "explain examples/send.py", prose=False)
    assert out[0].path == impl.path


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


def _script_chunks(source: str, path: str = "web/main.js") -> list[CodeUnit]:
    from server.code.domain.extract.chunker import chunk_file
    from server.code.domain.extract.lang_typescript import parse_typescript
    from server.code.domain.units import unit_from_chunk

    chunks = chunk_file(parse_typescript(path, source.encode()))
    units = [unit_from_chunk(vars(chunk)) for chunk in chunks]
    for unit in units:
        unit.via = "both"
    return units


def _first_script_hit(units: list[CodeUnit], query: str) -> CodeUnit:
    from server.code.app.search.window import _diversify

    ranked = _apply_fusion_signals(units, query)
    page, _, _ = _diversify(ranked, top_k=1)
    return page[0]


@pytest.mark.parametrize(
    "query",
    [
        "If I pass {limit: 3}, what does truncate default to?",
        "If I pass {limit: 3, fast: true}, what does truncate default to?",
        "What happens if I pass {limit: 3, fast: true} and omit truncate?",
        "What does the default configuration do for {limit: 3, fast: true}?",
    ],
)
def test_a_question_about_an_omitted_option_keeps_its_default(query: str) -> None:
    table, guard = _script_chunks(
        "export const config = { limit: 1, truncate: false, fast: false };\n"
        "function validate(opts) { if (opts.limit && opts.fast) return opts.limit; }\n"
    )
    table.score, guard.score = 0.030, 0.026
    assert _first_script_hit([table, guard], query).body == table.body


def test_a_follow_up_can_supply_another_option_outside_the_object() -> None:
    table, guard = _script_chunks(
        "export const config = { limit: 1, fast: false, truncate: false };\n"
        "function validate(t) { if (t.limit && t.fast && t.truncate) throw Error(); }\n"
    )
    table.score, guard.score = 0.030, 0.026
    query = "What does api.read({limit: 3, fast: true}) return? What if I also "
    assert _first_script_hit([table, guard], query + "set truncate: true?").body == guard.body
    assert _first_script_hit([table, guard], query + "omit truncate?").body == table.body


@pytest.mark.parametrize(
    "options",
    [
        "default: true, limit: 3",
        "limit: 3, defaults: false",
        '"default": true, limit: 3',
        'limit: 3, mode: "default"',
        "mode: 'defaults', limit: 3",
        "mode: 'default', limit: 3, fast: true",
    ],
)
def test_default_in_an_option_key_or_value_does_not_request_the_table(options: str) -> None:
    table, guard = _script_chunks(
        "export const config = { limit: 1, default: false, defaults: true, mode: 'auto' };\n"
        "function validate(t) {\n"
        "    if (t.limit && (t.default || t.defaults || t.mode)) throw Error();\n}\n"
    )
    table.score, guard.score = 0.030, 0.026
    query = f"What does api.read({{{options}}}) return?"
    assert _first_script_hit([table, guard], query).body == guard.body
    explicit = f"What default applies if I pass {{{options}}}?"
    assert _first_script_hit([table, guard], explicit).body == table.body


def test_only_the_requested_member_can_displace_its_option_table() -> None:
    table, reader, writer, helper = _script_chunks(
        "export const config = {\n    limit: 1, fast: false, mode: 'auto',\n"
        "    read(opts) {\n        if (opts.limit) return opts.fast;\n    },\n"
        "    write(opts) { if (opts.limit && opts.fast) throw Error(); }\n};\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
    )
    table.score, reader.score, writer.score, helper.score = 0.030, 0.026, 0.026, 0.026
    units = [table, reader, writer, helper]
    query = "What does config.read({limit: 3, fast: true}) return?"
    assert _first_script_hit(units, query).body == reader.body
    for other in (
        "What does config contain for {limit: 3, fast: true}?",
        "What does config.read({limit: 3, fast: true}) return if I omit mode?",
        "What does config.read({limit: 3, fast: true}) default to?",
        "What does config contain after config.read({limit: 3, fast: true})?",
        "What does config.send({limit: 3, fast: true}) return?",
        "What does other.config.read({limit: 3, fast: true}) return?",
    ):
        assert _first_script_hit(units, other).body == table.body
    reader.score = 0.010
    assert _first_script_hit(units, query).body == table.body


@pytest.mark.parametrize(
    ("query", "helper_name", "guard"),
    [
        ("What does config.read({limit: 0}) return?", "limit", "if (r.limit) return r.limit;"),
        (
            "What does config.read({limit: 0, fast: true}) return?",
            "limit",
            "if (r.limit) return r.fast;",
        ),
        ("What does api.read({limit: 0}) return?", "validate", "if (r.limit) return r.limit;"),
        (
            "What does api.read({limit: 0, fast: true}) return?",
            "validate",
            "if (r.limit) return s.fast;",
        ),
    ],
)
def test_an_unrelated_check_cannot_displace_the_requested_table(
    query: str, helper_name: str, guard: str
) -> None:
    table, method, helper = _script_chunks(
        "export const config = {\n    limit: 1, fast: false,\n"
        "    read(o) { return o.limit || this.limit; }\n};\n"
        f"function {helper_name}(r, s) {{ {guard} }}\n"
    )
    table.score, method.score, helper.score = 0.030, 0.010, 0.026
    # An option can have the same spelling as an unrelated helper.
    assert _first_script_hit([table, method, helper], query).body == table.body


def test_checks_in_a_different_class_cannot_replace_an_option_table() -> None:
    table, method, owner = _script_chunks(
        "export const config = { limit: 1, fast: false };\n"
        "class Receiver { validate(r) { if (r.limit) return r.fast; } }\n"
    )
    table.score, method.score, owner.score = 0.030, 0.026, 0.010
    query = "What does api.read({limit: 0, fast: true}) return?"
    assert _first_script_hit([table, method, owner], query).body == table.body


@pytest.mark.parametrize(
    "use",
    [
        "return { ...options, ...opts };",
        "return { ...options, ...opts }; // write(opts)",
        "if (opts.save) return write(opts); return { ...options, ...opts };",
        "if (opts.save) { return write(opts); } return { ...options, ...opts };",
        "log('write(opts)'); return { ...options, ...opts };",
        "audit.write(opts); return { ...options, ...opts };",
        "write(auditOptions); return { ...options, ...opts };",
        "opts = auditOptions; write(opts); return { ...options, ...opts };",
        "const write = audit.log; write(opts); return { ...options, ...opts };",
        "return { ...options, ...opts, save: () => { write(opts); } };",
        "return function save() { write(opts); };",
        "return () => (write(opts));",
        "return { save() { write(opts); } };",
    ],
)
def test_a_named_reader_keeps_its_options_ahead_of_a_separate_writer(use: str) -> None:
    table, reader, writer = _script_chunks(
        "export const options = { limit: 1, fast: false, size: 20 };\n"
        f"export function read(opts) {{\n    {use}\n}}\n"
        "export function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
    )
    table.score, reader.score, writer.score = 0.030, 0.019, 0.026
    for query in (
        "What does read({limit: 3, fast: true}) return?",
        "What does api.read({limit: 3, fast: true}) return?",
        "I call read with {limit: 3, fast: true}. What does it return?",
        "I call read with {limit: getLimit(), fast: true}. What does it return?",
        "I call read with {limit: 3, fast: true}. What does it return (if anything)?",
        "When I call read with {limit: 3, fast: true}, what does console.log(result) print?",
        "What does read({limit: 3, fast: true, save: false}) return?",
    ):
        assert _first_script_hit([table, reader, writer], query).body == table.body


@pytest.mark.parametrize(
    "dispatch",
    [
        "if (opts.save) return write(opts); return read(opts);",
        "if (opts.save) { return write(opts); } else { return read(opts); }",
        "return opts.save ? write(opts) : read(opts);",
    ],
)
def test_an_export_can_dispatch_to_different_operations(dispatch: str) -> None:
    dispatch = dispatch.replace("read(opts)", "read(opts, 'limit')")
    table, reader, writer, wrapper = _script_chunks(
        "const options = {\n    limit: 1, fast: false\n};\n"
        "function read(opts, key) { return opts[key]; }\n"
        "function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        f"module.exports = function (opts) {{ {dispatch} }};\n",
        "web/read.js",
    )
    table.score, reader.score, writer.score, wrapper.score = 0.030, 0.019, 0.026, 0.014
    query = "What does read({limit: 3, fast: true}) return?"
    assert _first_script_hit([table, reader, writer, wrapper], query).body == table.body
    wrapper.body = (
        "module.exports = function (opts) { write(opts); return read(opts, 'limit'); };\n"
    )
    assert _first_script_hit([table, reader, writer, wrapper], query).body == writer.body


@pytest.mark.parametrize("key", ["'truncate'", '"truncate"'])
def test_a_quoted_option_can_supply_the_requested_default(key: str) -> None:
    table, guard = _script_chunks(
        f"export const options = {{ limit: 1, fast: false, {key}: true }};\n"
        "function validate(o) { if (o.limit && o.fast) throw Error(); }\n"
    )
    table.score, guard.score = 0.030, 0.026
    query = "What does read({limit: 3, fast: false}) return if I omit truncate?"
    assert _first_script_hit([table, guard], query).body == table.body
    assert _first_script_hit([table, guard], query.split(" if")[0] + "?").body == guard.body


@pytest.mark.parametrize(
    ("parameters", "checked", "arguments", "linked"),
    [
        ("opts = options", "options", "{limit: 3, fast: true}", False),
        ("opts, auditOpts", "auditOpts", "{limit: 3, fast: true}", False),
        ("opts, auditOpts", "auditOpts", "{limit: 3, fast: true}, {x: 2}", False),
        ("items, opts", "opts", "rows, {limit: 3, fast: true}", True),
    ],
)
def test_the_validator_must_check_the_supplied_position(
    parameters: str, checked: str, arguments: str, linked: bool
) -> None:
    table, reader, guard = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        f"export function read({parameters}) {{ validate({checked}); return opts; }}\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
    )
    table.score, reader.score, guard.score = 0.030, 0.019, 0.026
    query = f"What does read({arguments}) return?"
    assert (
        _first_script_hit([table, reader, guard], query).body == (guard if linked else table).body
    )


@pytest.mark.parametrize(
    ("setup", "owner"),
    [
        ("", "telemetry"),
        ("opts = telemetry;", "opts"),
        ("", "opts"),
        ("if (typeof opts.log !== 'function') return;", "opts"),
    ],
)
def test_a_helper_must_read_the_fields_from_its_input(setup: str, owner: str) -> None:
    table, reader, guard = _script_chunks(
        "export const options = { enabled: true, verbose: false };\n"
        "export function read(opts) { log(opts); return { ...options, ...opts }; }\n"
        f"function log(opts) {{ {setup} if ({owner}.enabled && {owner}.verbose) track(opts); }}\n"
    )
    table.score, reader.score, guard.score = 0.030, 0.019, 0.026
    query = "What does read({enabled: true, verbose: true}) return?"
    expected = guard if not setup.startswith("opts =") and owner == "opts" else table
    assert _first_script_hit([table, reader, guard], query).body == expected.body


def test_a_different_module_can_import_only_the_option_table() -> None:
    table, writer = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "export function write(o) { if (o.limit && o.fast) throw Error(); }\n",
        "web/options.js",
    )
    imported, reader = _script_chunks(
        "import { options } from './options.js';\n"
        "export function read(o) { return { ...options, ...o }; }\n",
        "web/api.js",
    )
    table.score, writer.score, reader.score, imported.score = 0.030, 0.026, 0.017, 0.009
    reader.via = imported.via = "lexical"
    query = "What does api.read({limit: 3, fast: true}) return?"
    assert _first_script_hit([table, writer, reader, imported], query).body == table.body


def test_another_modules_reader_can_share_the_local_workers_name() -> None:
    table, reader, guard = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "export function read(opts) { validate(opts); return opts; }\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); }\n",
        "web/options.js",
    )
    imported, member, api = _script_chunks(
        "import { options } from './options.js';\n"
        "export const api = { read(opts) { return { ...options, ...opts }; } };\n",
        "web/api.js",
    )
    table.score, reader.score, guard.score = 0.030, 0.019, 0.026
    imported.score, member.score, api.score = 0.009, 0.017, 0.009
    query = "What does api.read({limit: 3, fast: true}) return?"
    assert _first_script_hit([table, reader, guard], query).body == guard.body
    assert (
        _first_script_hit([table, reader, guard, imported, member, api], query).body == table.body
    )


def test_a_named_member_keeps_its_options_ahead_of_a_separate_writer() -> None:
    table, reader, owner, writer = _script_chunks(
        "export const options = { limit: 1, fast: false, size: 20 };\n"
        "export const api = { read(opts) { return { ...options, ...opts }; } };\n"
        "export function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
    )
    table.score, reader.score, owner.score, writer.score = 0.030, 0.019, 0.002, 0.026
    query = "What does api.read({limit: 3, fast: true}) return?"
    assert _first_script_hit([table, reader, owner, writer], query).body == table.body


@pytest.mark.parametrize("case", ["split", "gap", "ordinal", "ambiguous", "arrow", "callback"])
def test_a_named_reader_must_call_one_identifiable_option_check(case: str) -> None:
    table, guard, reader = _script_chunks(
        "const options = {\n    limit: 1, fast: false\n};\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        "export const read = (opts) => validate(opts);\n"
    )
    assert table.kind == "class_skeleton"
    table.score, guard.score, reader.score = 0.030, 0.026, 0.019
    other = []
    if case in ("split", "gap"):
        reader.body = "export function read(opts) {\n    prepare(opts);\n"
        reader.end_line = reader.start_line + 1
        start = reader.end_line + (2 if case == "gap" else 1)
        other.append(
            reader.model_copy(
                update={
                    "start_line": start,
                    "end_line": start + 1,
                    "body": "// … continued from export function read(opts) {\n"
                    "    return validate(opts);\n}\n",
                }
            )
        )
    if case == "callback":
        reader.body = "export function read(opts) { return () => validate(opts); }\n"
    if case in ("ordinal", "ambiguous"):
        if case == "ambiguous":
            other.append(guard.model_copy(update={"score": 0.004}))
        guard.symbol += "#2"
    hit = _first_script_hit(
        [table, guard, reader, *other], "What does read({limit: 3, fast: true}) return?"
    )
    expected = table if case in ("gap", "ambiguous", "callback") else guard
    assert hit.body == expected.body


def test_a_named_reader_can_check_options_directly_or_through_its_export() -> None:
    source = (
        "const options = {\n    limit: 1, fast: false\n};\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); return opts; }\n"
    )
    query = "What does api.read({limit: 3, fast: true}) return?"
    table, guard, reader = _script_chunks(
        source + "export function read(opts) { validate(opts); return opts.limit; }\n"
    )
    table.score, guard.score, reader.score = 0.030, 0.026, 0.019
    assert _first_script_hit([table, reader, guard], query).body == guard.body
    table, guard, reader, wrapper = _script_chunks(
        source + "function read(opts, key) { return opts[key]; }\n"
        "module.exports = function (opts) { return read(validate(opts), 'limit'); };\n",
        "web/read.js",
    )
    table.score, guard.score, reader.score, wrapper.score = 0.030, 0.026, 0.019, 0.014
    assert _first_script_hit([table, reader, guard, wrapper], query).body == guard.body
    wrapper.body = "module.exports = function (opts) { validate(opts); return opts; };\n"
    assert _first_script_hit([table, reader, guard, wrapper], query).body == table.body
    assert _first_script_hit([table, reader, guard], query).body == table.body


@pytest.mark.parametrize(
    ("prefix", "suffix", "name"),
    [
        ("export ", "", "read"),
        ("", "export { read };", "read"),
        ("", "module.exports.read = read;", "api.read"),
    ],
)
def test_the_named_export_can_bypass_the_default_export(
    prefix: str, suffix: str, name: str
) -> None:
    table, reader, guard, wrapper = _script_chunks(
        "export const config = { limit: 1, fast: false };\n"
        + prefix
        + "function read(opts) { return { ...config, ...opts }; }\n"
        "function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        "export default function(opts) { write(opts); return read(opts); }\n" + suffix,
        "web/read.js",
    )
    table.score, reader.score, guard.score, wrapper.score = 0.030, 0.019, 0.026, 0.014
    query = f"What does {name}({{limit: 3, fast: true}}) return?"
    assert _first_script_hit([table, reader, guard, wrapper], query).body == table.body


@pytest.mark.parametrize("prefix", ["", "I import read from './read'. "])
@pytest.mark.parametrize("call", ["", "write(opts); "])
@pytest.mark.parametrize("name", ["", " get"])
def test_the_default_export_must_call_the_option_check(prefix: str, call: str, name: str) -> None:
    table, writer, wrapper = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "export function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        f"export default function{name}(opts) {{ " + call + "return { ...options, ...opts }; }\n",
        "web/read.js",
    )
    table.score, writer.score, wrapper.score = 0.030, 0.026, 0.019
    query = prefix + "What does read({limit: 3, fast: true}) return?"
    assert (
        _first_script_hit([table, writer, wrapper], query).body == (writer if call else table).body
    )


@pytest.mark.parametrize("name", ["read", "{ read }"])
def test_a_default_import_can_bypass_a_namesake_export(name: str) -> None:
    table, reader, wrapper, guard = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "export function read(opts) { validate(opts); return opts; }\n"
        "export default function get(opts) { return { ...options, ...opts }; }\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); }\n",
        "web/read.js",
    )
    table.score, reader.score, wrapper.score, guard.score = 0.030, 0.019, 0.014, 0.026
    query = f"I import {name} from './read'. What does read({{limit: 3, fast: true}}) return?"
    expected = table if name == "read" else guard
    assert _first_script_hit([table, reader, guard, wrapper], query).body == expected.body


@pytest.mark.parametrize("binding", ["read", "get as read", "read, other"])
@pytest.mark.parametrize("include_reader", [True, False])
def test_a_named_import_cannot_use_the_default_export(binding: str, include_reader: bool) -> None:
    table, writer, reader, wrapper = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        "function get(opts) { return { ...options, ...opts }; }\n"
        "export default function(opts) { write(opts); return get(opts); }\n"
        "export { get as read };\n",
        "web/read.js",
    )
    table.score, writer.score, reader.score, wrapper.score = 0.030, 0.026, 0.019, 0.014
    query = (
        f"I import {{ {binding} }} from './read'. What does read({{limit: 3, fast: true}}) return?"
    )
    units = [table, writer, wrapper] + ([reader] if include_reader else [])
    assert _first_script_hit(units, query).body == table.body


def test_separate_exports_leave_the_entry_point_uncertain() -> None:
    table, writer, reader = _script_chunks(
        "export const options = { limit: 1, fast: false };\n"
        "function write(opts) { if (opts.limit && opts.fast) throw Error(); }\n"
        "function get(opts) { return { ...options, ...opts }; }\n"
        "export { get as read };\n",
        "web/read.js",
    )
    table.score, writer.score, reader.score = 0.030, 0.026, 0.019
    query = "What does read({limit: 3, fast: true}) return?"
    assert _first_script_hit([table, reader, writer], query).body == table.body


def test_an_export_can_call_a_worker_in_a_loop_beside_a_callback() -> None:
    table, guard, reader, wrapper = _script_chunks(
        "const options = {\n    limit: 1, fast: false\n};\n"
        "function validate(opts) { if (opts.limit && opts.fast) throw Error(); return opts; }\n"
        "function read(opts, item, format) { return format(item, opts.limit); }\n"
        "module.exports = function (items, opts) {\n"
        "    const checked = validate(opts);\n"
        "    const format = function (item) { return String(item); };\n"
        "    for (const item of items) { emit(item, read(checked, item, format)); }\n"
        "};\n",
        "web/read.js",
    )
    table.score, guard.score, reader.score, wrapper.score = 0.030, 0.026, 0.019, 0.014
    query = "What does api.read(items, {limit: 3, fast: true}) return?"
    assert _first_script_hit([table, reader, guard, wrapper], query).body == guard.body


@pytest.mark.parametrize("repetitions", [100, 400])
@pytest.mark.parametrize("snippet", [".button{color:green;opacity:0.8;}", "if(x){x.run();}"])
def test_script_literals_keep_their_score_and_the_next_handler(
    repetitions: int, snippet: str
) -> None:
    css = snippet * repetitions
    *literal, handler = _script_chunks(
        f'style.textContent = "{css}";\n\nbutton.onclick = () => {{ save(document.body); }};\n'
    )
    (logger,) = _script_chunks("function log() { return false; }", "web/log.js")
    logger.score = 0.014
    for part in literal:
        part.score = 0.004
    handler.score = 0.032
    query = "What happens when I click the save button?"
    assert _first_script_hit([*literal, handler, logger], query).body == handler.body
    literal[0].score = 0.032
    assert (
        _first_script_hit([*literal, logger], "What color will the button have?").body
        == literal[0].body
    )


@pytest.mark.parametrize("prefix,suffix", [("document.write(", ");"), ("scripts = [", "];")])
def test_a_long_script_literal_can_be_an_argument_or_element(prefix: str, suffix: str) -> None:
    code = "if(x){x.run();}" * 900
    pieces = _script_chunks(f'{prefix}"{code}"{suffix}\n')
    (logger,) = _script_chunks("function log() { return false; }", "web/log.js")
    logger.score = 0.014
    pieces[0].score = 0.032
    assert len(pieces) > 1
    assert _first_script_hit([*pieces, logger], "What script is passed?").body == pieces[0].body
    pieces[1].score = 0.032
    assert _first_script_hit([pieces[1], logger], "What script is passed?").body == pieces[1].body


def test_a_minified_line_penalty_stops_at_its_last_fragment() -> None:
    packed = "window.modules = [" + "function(t){return t.limit||0;}," * 400 + "];"
    *pieces, handler = _script_chunks(
        packed + "\n\nbutton.onclick = () => { save(document.body); };\n", "dist/app.js"
    )
    assert len(pieces) > 1 and all(u.start_line == 1 for u in pieces)
    (logger,) = _script_chunks("function log() { return false; }", "web/log.js")
    logger.score = 0.014
    for part in pieces:
        part.score = 0.032
    query = "What happens when I click the save button?"
    assert _first_script_hit([*pieces, logger], query).body == logger.body
    handler.score = 0.032
    assert _first_script_hit([*pieces, handler, logger], query).body == handler.body


def test_a_bundle_wrapper_can_share_a_chunk_with_a_packed_line() -> None:
    packed = "if(x.ready){x.render();}" * 32
    wrapped, handler = _script_chunks(
        "window.modules = [function(x){\n" + packed + "}];\n\n"
        "button.onclick = () => { save(document.body); };\n",
        "dist/app.js",
    )
    (source,) = _script_chunks("function render() { return draw(); }", "web/draw.js")
    assert wrapped.start_line < wrapped.end_line
    wrapped.score, source.score = 0.032, 0.023
    query = "What does the user see when the item is ready?"
    assert _first_script_hit([wrapped, source], query).body == source.body
    handler.score = 0.032
    assert _first_script_hit([wrapped, handler, source], query).body == handler.body


def test_a_short_module_factory_needs_evidence_of_packed_code_in_the_same_file() -> None:
    packed = "if(x.ready){x.render();}" * 32
    wrapped, factory, handler = _script_chunks(
        "window.registry = {1:[function(r,m,e){\n" + packed + "\n\n"
        "},{}],2:[function(r,m,e){\nm.exports=function(x){return x+1};\n\n},{}]};\n\n"
        "button.onclick = () => { save(document.body); };\n",
        "dist/app.js",
    )
    (source,) = _script_chunks("function render() { return draw(); }", "web/draw.js")
    wrapped.score, factory.score, source.score, handler.score = 0.018, 0.032, 0.023, 0.032
    query = "What does the user see when the item is ready?"
    assert _first_script_hit([factory, source], query).body == factory.body
    assert _first_script_hit([wrapped, factory, source], query).body == source.body
    assert _first_script_hit([wrapped, factory, handler, source], query).body == handler.body


def _packed_script() -> CodeUnit:
    return CodeUnit(
        path="public/assets/main.mjs",
        start_line=4,
        end_line=4,
        kind="other",
        body="// … continued from function(t){\n" + "function f(t){return t.limit||0;};" * 100,
        score=0.032,
    )


def _source_script() -> CodeUnit:
    return CodeUnit(
        path="core/request.ts",
        symbol="core.request::cap",
        start_line=11,
        end_line=13,
        kind="function",
        body="function cap(t) {\n    return t.limit ?? 1;\n}",
        score=0.025,
    )


def test_source_function_outranks_an_anonymous_minified_script() -> None:
    packed, source = _packed_script(), _source_script()
    ranked = _apply_fusion_signals(
        [packed, source], "What value does api.read return with no limit?"
    )
    assert [u.path for u in ranked] == [source.path, packed.path]
    assert ranked[-1].score > 0
    budget = budget_units([packed, source], 0)[1] - 1
    page, used = budget_units(ranked, budget)
    assert used <= budget
    assert page[0].body == source.body and page[1].elided


@pytest.mark.parametrize(
    "other",
    [
        "README.md",
        "tests/input.js",
        "generated/api.js",
        "e2e/loader.ts",
        "cypress/support/loader.ts",
        "ci/loader.js",
        "docs/loader.js",
    ],
)
def test_only_a_competing_source_function_displaces_a_minified_script(other: str) -> None:
    packed = _packed_script()
    source = _source_script().model_copy(update={"path": other})
    ranked = _apply_fusion_signals([packed, source], "What does the loader return?")
    assert ranked[0].path == packed.path
    assert ranked[0].score >= packed.score


@pytest.mark.parametrize(
    ("extension", "declaration"),
    [
        ("js", "const config"),
        ("js", "/** Parsed request options */\nconst config"),
        ("ts", "export const config: RequestOptions"),
        ("ts", "// Keep these defaults immutable\nconst config: Readonly<api.Options>"),
    ],
)
def test_script_answer_prefers_an_option_guard_to_a_table_of_defaults(
    extension: str, declaration: str
) -> None:
    table = CodeUnit(
        path=f"core/request.{extension}",
        symbol="core.request::config",
        via="both",
        kind="class_skeleton",
        start_line=1,
        end_line=1,
        body=declaration + " = { limit: 1, truncate: false };",
        score=0.030,
    )
    guard = CodeUnit(
        path=table.path,
        symbol="core.request::validate",
        via="both",
        start_line=7,
        end_line=9,
        kind="function",
        body="function validate(t) {\n    if (t.limit && !t.truncate) throw Error();\n}",
        score=0.026,
    )
    query = "What does api.read({limit: 3, truncate: false}) return?"
    ranked = _apply_fusion_signals([_packed_script(), table, guard], query)
    assert ranked[0].symbol == guard.symbol
    # The file earns the same total score. Only the unit receiving its lift changes.
    preview = _apply_fusion_signals([_packed_script(), table, guard], query, file_preview=True)
    assert preview[0].symbol == table.symbol
    assert sum(u.score for u in preview) == pytest.approx(sum(u.score for u in ranked))
    for target in ("the bundled api.read", "config.read"):
        explicit = query.replace("api.read", target)
        assert _apply_fusion_signals([table, guard], explicit)[0].symbol == table.symbol
    alternate = guard.model_copy(update={"symbol": "core.request::filter"})
    assert _apply_fusion_signals([table, guard, alternate], query)[0].symbol == table.symbol


def _split_script() -> tuple[CodeUnit, CodeUnit]:
    head = _source_script().model_copy(
        update={
            "via": "both",
            "body": "function cap(t) {\n    const first = t.limit;\n    let next;\n",
        }
    )
    tail = head.model_copy(
        update={
            "start_line": 14,
            "end_line": 15,
            "body": "// … continued from function cap(t) {\n    if (t.limit > 0) return t.limit;\n}",
            "score": 0.024,
        }
    )
    return head, tail


def test_a_split_script_function_keeps_the_part_that_checks_an_option() -> None:
    head, tail = _split_script()
    query = "I call api.read with {limit: 3}. What value does it return?"
    ranked = _apply_fusion_signals([_packed_script(), head, tail], query)
    assert ranked[0].start_line == tail.start_line


@pytest.mark.parametrize(
    "write",
    ["t.limit = t.limit || 3", "t.limit ??= 3", "t.limit += 3", "t.limit++", "++t.limit"],
)
def test_a_later_check_keeps_the_assignment_that_determines_the_option(write: str) -> None:
    head, tail = _split_script()
    head.body = f"function cap(t) {{\n    {write};\n    let next;\n"
    query = "What does cap({limit: 0}) return?"
    assert _first_script_hit([head, tail], query).body == head.body


def test_a_question_about_a_default_keeps_the_leading_function_part() -> None:
    head, tail = _split_script()
    head.body = "function cap(t) {\n    const first = t.limit || 3;\n    let next;\n"
    query = "What default does cap({limit: 0}) use?"
    assert _first_script_hit([head, tail], query).body == head.body


@pytest.mark.parametrize(
    "query",
    [
        "What does cap({limit: 0}) return?",
        "I call api.read with {limit: 0}. What value does it return?",
    ],
)
def test_one_option_check_keeps_the_leading_function_part(query: str) -> None:
    from server.code.app.search.window import _diversify

    head, tail = _split_script()
    head.body = "function cap(t) {\n    const rows = load();\n    if (t.limit === 0) return [];\n"
    tail.body = (
        "// … continued from function cap(t) {\n"
        "    if (t.limit > 0) return rows.slice(0, t.limit);\n    return rows;\n}"
    )
    tail.end_line = 16
    ranked = _apply_fusion_signals([head, tail], query)
    page, _, _ = _diversify(ranked, 1)
    assert [u.body for u in page] == [head.body]


@pytest.mark.parametrize(
    "check",
    [
        "if (t.limit === 0\n        || t.disabled) return [];",
        "const n = t.limit; if (n === 0) return [];",
        "if (empty(value(t.limit))) throw Error();",
    ],
)
def test_a_continuation_does_not_hide_an_early_result(check: str) -> None:
    head, tail = _split_script()
    head.body = "function cap(t) {\n    " + check + "\n"
    head.start_line = head.end_line - head.body.count("\n") + 1
    ranked = _apply_fusion_signals([head, tail], "What does cap({limit: 0}) return?")
    assert ranked[0].start_line == head.start_line


@pytest.mark.parametrize(
    "change",
    [
        {"line": "// if (t.limit > 0) return t.limit;"},
        {"line": 'const msg = "if (t.limit > 0) return t.limit;";'},
        {"line": "if (t.limits > 0) return t.limits;"},
        {"line": "if (enabled) log(t.limit, t.limit);"},
        {"line": "if (screen.limit) recordMetric(screen.limit);"},
        {"line": "if (t.limit) recordMetric(screen.limit);"},
        {"line": "if (screen.limit) recordMetric(t.limit);"},
        {"body": "function cap(t) { if (t.limit) return t.limit;\n}"},
        {"symbol": "core.request::another"},
        {"via": "vector"},
        {"score": 0.018},
    ],
)
def test_a_qualified_read_in_a_close_match_is_required(change: dict) -> None:
    head, tail = _split_script()
    if "line" in change:
        change = {"body": "// … continued from function cap(t) {\n" + change["line"] + "\n}"}
    ranked = _apply_fusion_signals(
        [head, tail.model_copy(update=change)], "What does api.read({limit: 3}) return?"
    )
    assert ranked[0].start_line == head.start_line


@pytest.mark.parametrize(
    "query,prose",
    [
        ("What does public/assets/main.mjs return?", True),
        ("What does public/assets/main.mjs#L4 return?", True),
        ("What does @public/assets/main.mjs return?", True),
        ("What does the generated code return?", True),
        ("How does the minified bundle handle an unset limit?", True),
        ("What does the loader return?", False),
    ],
)
def test_an_explicit_script_request_keeps_its_score(query: str, prose: bool) -> None:
    packed = _packed_script()
    ranked = _apply_fusion_signals([packed, _source_script()], query, prose=prose)
    assert ranked[0].score >= packed.score


@pytest.mark.parametrize(
    "query",
    [
        'What does api.read({extension: ".js", limit: 1}) return?',
        "How does the loader handle .ts files?",
    ],
)
def test_a_script_extension_alone_does_not_identify_a_file(query: str) -> None:
    packed, source = _packed_script(), _source_script()
    ranked = _apply_fusion_signals([packed, source], query)
    assert [u.path for u in ranked] == [source.path, packed.path]


def test_packed_documentation_keeps_the_lower_score_for_an_orientation_query() -> None:
    packed = "if(x.ready){x.render();}" * 32
    (documentation,) = _script_chunks(packed, "docs/main.js")
    (source,) = _script_chunks("function start() { return run(); }", "scripts/start.js")
    source.score, documentation.score = 0.033, 0.032
    query = "Where does this project start?"
    assert _first_script_hit([source, documentation], query).path == source.path


def test_a_named_function_or_a_long_data_line_keeps_its_score() -> None:
    packed = _packed_script()
    for unit in (
        packed.model_copy(update={"kind": "function", "symbol": "helpers::cap"}),
        packed.model_copy(update={"body": "const data = [" + "1," * 2000 + "];"}),
    ):
        ranked = _apply_fusion_signals([unit, _source_script()], "How does the loader work?")
        assert ranked[0].score >= unit.score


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
    "query",
    ["how is the write lock acquired", "how does the writer take a file lock before a flush"],
)
@pytest.mark.parametrize(
    "path",
    [
        "Cargo.lock",
        "uv.lock",
        "src/test_writer.py",
        "src/writer.test.ts",
        ".github/workflows/a.yml",
    ],
)
def test_a_question_about_a_lock_still_demotes_files_beside_the_source(
    query: str, path: str
) -> None:
    source = _u("src/store/writer.py", 0.030)
    out = _apply_fusion_signals([_u(path, 0.031), source], query)
    assert [u.path for u in out] == [source.path, path]


@pytest.mark.parametrize(
    "path",
    [
        "uv.lock",
        "pdm.lock",
        "api/Pipfile.lock",
        "deno.lock",
        "flake.lock",
        "mix.lock",
        "app/pubspec.lock",
        "Package.resolved",
        "src/App/packages.lock.json",
        "gradle.lockfile",
    ],
)
def test_lockfiles_of_other_package_managers_are_demoted_unless_asked_for(path: str) -> None:
    source = _u("src/client.py", 0.030)
    lock = _u(path, 0.031)
    asked = "which version is pinned in the {}"
    assert _apply_fusion_signals([lock, source], "how are requests sent")[0].path == source.path
    for words in ("lockfile", "lock file", "lock files"):
        assert _apply_fusion_signals([lock, source], asked.format(words))[0].path == path


@pytest.mark.parametrize(
    "asked",
    [
        "how does the server lock a file before writing",
        "where does the code lock the file",
        "how does the lock on a lock table reach the file",
    ],
)
def test_a_question_about_locking_a_file_does_not_ask_for_the_lockfile(asked: str) -> None:
    source = _u("src/storage.py", 0.030)
    out = _apply_fusion_signals([_u("uv.lock", 0.031), source], asked)
    assert out[0].path == source.path


@pytest.mark.parametrize("name", ["Package.resolved", "gradle.lockfile", "npm-shrinkwrap.json"])
def test_a_lockfile_named_in_the_question_keeps_its_rank(name: str) -> None:
    source = _u("src/resolver.py", 0.030)
    out = _apply_fusion_signals([_u(name, 0.031), source], f"which version does {name} pin")
    assert out[0].path == name


# 26 lexemes in 50 words: over the limit only if repeated words count.
_REPEATED_WORDS = (
    "When I change the name of a package and then I change it back I see a change in the {} and "
    "I want to know why the version is different after I change it back to the same name and run "
    "the same command in the same directory"
)
_FILLER = " ".join(f"detail{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(60))


@pytest.mark.parametrize("words", ["lockfile", "lock file", "lock files"])
@pytest.mark.parametrize(
    ("report", "asks"),
    [
        (_REPEATED_WORDS, True),
        (f"the {{}} is stale after an upgrade {_FILLER}", True),
        (f"the resolver stalls after an upgrade {_FILLER} in the {{}}", False),
    ],
    ids=["repeated words", "opening of a long report", "end of a long report"],
)
def test_each_spelling_of_lockfile_has_the_same_length_limit(
    report: str, asks: bool, words: str
) -> None:
    lock, source = _u("uv.lock", 0.031), _u("src/parser.rs", 0.030)
    out = _apply_fusion_signals([lock, source], report.format(words))
    assert out[0].path == (lock if asks else source).path


def test_rust_benches_are_demoted_unless_asked_for() -> None:
    source, bench = _u("src/parser.rs", 0.030), _u("benches/parser.rs", 0.031)
    out = _apply_fusion_signals([bench, source], "how does the parser read a token")
    assert out[0].path == source.path
    out = _apply_fusion_signals([bench, source], "where are the parser benches")
    assert out[0].path == bench.path
