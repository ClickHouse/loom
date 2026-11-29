"""Chunk-kind ranking follows the deployment setting or a request override."""

from __future__ import annotations

import pytest

from server.code.app.search.definitions import _place_definitions
from server.code.app.search.priors import (
    _KIND_PRIOR_TABLES,
    _STRUCTURAL_KIND_BOOST,
    _apply_kind_prior,
    _kind_prior_table,
    query_names_file,
    structural_kind,
)
from server.code.app.search.window import _saturate_files
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.units import CodeUnit

# A question past `code_search_query_max_tokens` lexemes: an issue body.
_REPORT = (
    "The query cache returns a stale result after the table is altered. Reading the "
    "entry checks the key and the expiry and never the schema version, so a column "
    "added between two runs is missing from the second answer although the statement "
    "text is equal. It happens with every storage engine we tried and with the cache "
    "size at its default. Restarting the server clears it until the table changes again."
)


def _u(path: str, kind: str, score: float, symbol: str = "") -> CodeUnit:
    return CodeUnit(unit_id=f"{path}:{symbol}", path=path, kind=kind, score=score, symbol=symbol)


def test_tables_are_bounded_and_ordered() -> None:
    for name in ("default", "flat"):
        t = _KIND_PRIOR_TABLES[name]
        assert set(t) == {"function", "class_skeleton", "other", "comment_block", "file_header"}
        assert all(0.6 <= v <= 1.0 for v in t.values()), t
        assert t["function"] >= t["class_skeleton"] >= t["other"] >= t["comment_block"]
        assert t["file_header"] == min(t.values())
    # flat is flatter: every distance from 1.0 is smaller or equal
    for k, v in _KIND_PRIOR_TABLES["flat"].items():
        assert 1.0 - v <= 1.0 - _KIND_PRIOR_TABLES["default"][k]
    assert _KIND_PRIOR_TABLES["structural"] == {}
    assert 1.0 + _STRUCTURAL_KIND_BOOST <= 1.15 + 1e-9


def test_unset_follows_the_deployment_and_request_override_wins(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_search_kind_prior", "flat")
    assert _kind_prior_table(None) is _KIND_PRIOR_TABLES["flat"]
    assert _kind_prior_table("off") is None  # request override wins
    assert _kind_prior_table("deafult") is None  # a typo is not an arm
    assert _kind_prior_table("default") is _KIND_PRIOR_TABLES["default"]
    assert _kind_prior_table("STRUCTURAL") == {}
    monkeypatch.setattr(settings, "code_search_kind_prior", "structural")
    assert _kind_prior_table(None) is _KIND_PRIOR_TABLES["structural"]
    assert _kind_prior_table("flat") is _KIND_PRIOR_TABLES["flat"]
    monkeypatch.setattr(settings, "code_search_kind_prior", "off")
    assert _kind_prior_table(None) is None


def test_header_demoted_below_the_function_that_implements() -> None:
    header = _u("src/Storages/MergeTree/MergeTreeData.h", "file_header", 0.032)
    impl = _u("src/Storages/MergeTree/MergeTreeData.cpp", "function", 0.030, "DB::MergeTreeData::x")
    out, explain = _apply_kind_prior(
        [header, impl], "how are parts loaded", _KIND_PRIOR_TABLES["default"]
    )
    assert [u.kind for u in out] == ["function", "file_header"]
    assert out[-1].score == pytest.approx(0.032 * 0.6)
    assert explain == "kind_prior=default"


def test_prior_is_multiplicative_and_never_drops() -> None:
    units = [
        _u(f"src/{k}.cpp", k, 0.030) for k in ("function", "class_skeleton", "other", "file_header")
    ]
    out, _ = _apply_kind_prior(units, "zzz qqq", _KIND_PRIOR_TABLES["default"])
    by_kind = {u.kind: u.score for u in out}
    assert len(out) == 4 and all(s > 0 for s in by_kind.values())
    for k, f in _KIND_PRIOR_TABLES["default"].items():
        if k in by_kind:
            assert by_kind[k] == pytest.approx(0.030 * f)


def test_unknown_kind_is_untouched() -> None:
    sym = _u("src/A.cpp", "symbol", 0.030)
    out, _ = _apply_kind_prior([sym], "zzz qqq", _KIND_PRIOR_TABLES["default"])
    assert out[0].score == 0.030


def test_query_naming_a_file_skips_the_prior() -> None:
    header = _u("src/IO/WriteBufferFromS3.h", "file_header", 0.032)
    impl = _u("src/IO/WriteBufferFromS3.cpp", "function", 0.030)
    out, explain = _apply_kind_prior(
        [header, impl], "why does src/IO/WriteBufferFromS3.cpp retry", _KIND_PRIOR_TABLES["default"]
    )
    assert [u.kind for u in out] == ["file_header", "function"]
    assert out[0].score == 0.032
    assert explain == "kind_prior=default:skip_file"


@pytest.mark.parametrize(
    "q,named",
    [
        ("why does src/IO/WriteBufferFromS3.cpp retry", True),
        ("parseQuery.cpp:120 loop", True),
        ('fix for "MergeTreeData.h"', True),
        ("what is in docs/en/sql.md", True),
        ("how does the query cache work", False),
        ("WriteBufferFromS3 upload", False),
        ("the s3 reader", False),
    ],
)
def test_query_names_file(q: str, named: bool) -> None:
    assert query_names_file(q) is named


def test_test_intent_skips_the_prior() -> None:
    sql = _u("tests/queries/0_stateless/02494_query_cache.sql", "other", 0.031)
    impl = _u("src/Interpreters/Cache/QueryResultCache.cpp", "function", 0.030)
    out, explain = _apply_kind_prior(
        [sql, impl], "which stateless test covers the query cache", _KIND_PRIOR_TABLES["default"]
    )
    assert out[0].kind == "other" and out[0].score == 0.031
    assert explain == "kind_prior=default:skip_test_intent"


def test_a_test_word_past_the_opening_of_a_report_keeps_the_prior() -> None:
    header = _u("src/Interpreters/Cache/QueryResultCache.h", "file_header", 0.031)
    impl = _u("src/Interpreters/Cache/QueryResultCache.cpp", "function", 0.030)
    report = _REPORT + " The stateless test that covers eviction passes."
    out, explain = _apply_kind_prior([header, impl], report, _KIND_PRIOR_TABLES["default"])
    assert out[0].kind == "function"
    assert explain == "kind_prior=default:functions_first"


def _report_page() -> list[CodeUnit]:
    """The shape of a recorded report's ranking: three module-level chunks and a class
    skeleton that repeat the report's words, then the function its fix changed."""
    return [
        _u("lint/checkers/variables.py", "other", 0.040),
        _u("lint/checkers/design.py", "other", 0.038),
        _u("lint/checkers/classes.py", "class_skeleton", 0.035, "ClassChecker"),
        _u("lint/expand.py", "function", 0.030, "expand::is_ignored"),
        _u("lint/checkers/imports.py", "file_header", 0.025),
        _u("lint/run.py", "function", 0.020, "run::main"),
    ]


def test_a_report_is_ranked_functions_first() -> None:
    table = _KIND_PRIOR_TABLES["default"]
    out, explain = _apply_kind_prior(_report_page(), _REPORT, table)
    assert explain == "kind_prior=default:functions_first"
    # the functions in their order and at their scores, then the others in the table's
    assert [(u.kind, u.path) for u in out] == [
        ("function", "lint/expand.py"),
        ("function", "lint/run.py"),
        ("other", "lint/checkers/variables.py"),
        ("class_skeleton", "lint/checkers/classes.py"),
        ("other", "lint/checkers/design.py"),
        ("file_header", "lint/checkers/imports.py"),
    ]
    assert [u.score for u in out[:2]] == [0.030, 0.020]
    # one factor on the others: the best of them is level with the lowest function
    scale = 0.020 / (0.040 * table["other"])
    assert [u.score for u in out[2:]] == pytest.approx(
        [
            0.040 * table["other"] * scale,
            0.035 * table["class_skeleton"] * scale,
            0.038 * table["other"] * scale,
            0.025 * table["file_header"] * scale,
        ],
        abs=1e-6,
    )
    assert out[2].score <= out[1].score
    # the same units under a question of title length: the bounded table
    out, explain = _apply_kind_prior(_report_page(), "stale result from the query cache", table)
    assert [u.kind for u in out[:3]] == ["other", "class_skeleton", "other"]
    assert explain == "kind_prior=default"


def test_a_file_name_or_a_kind_word_in_a_report_does_not_change_its_ranking() -> None:
    table = _KIND_PRIOR_TABLES["flat"]
    plain, _ = _apply_kind_prior(_report_page(), _REPORT, table)
    for said in ("It shows when manage.py runs.", "The class that owns the entry is shared."):
        out, explain = _apply_kind_prior(_report_page(), f"{_REPORT} {said}", table)
        assert explain == "kind_prior=flat:functions_first"
        assert out == plain


def test_a_report_whose_opening_asks_for_tests_is_not_reordered() -> None:
    page = _report_page()
    out, explain = _apply_kind_prior(
        page, f"Which stateless test covers this? {_REPORT}", _KIND_PRIOR_TABLES["default"]
    )
    assert out == page and explain == "kind_prior=default:skip_test_intent"


def test_a_report_whose_opening_asks_for_documentation_keeps_the_bounded_prior() -> None:
    table = _KIND_PRIOR_TABLES["flat"]
    page = [
        _u("docs/guides/query-cache.md", "comment_block", 0.040),
        _u("src/cache/entry.py", "class_skeleton", 0.035, "Entry"),
        _u("src/cache/read.py", "function", 0.030, "read::lookup"),
        _u("src/cache/evict.py", "function", 0.010, "evict::sweep"),
    ]
    bounded = [0.040 * table["comment_block"], 0.035 * table["class_skeleton"], 0.030, 0.010]
    out, explain = _apply_kind_prior(page, f"Which guide documents this? {_REPORT}", table)
    # the page it asks for is a Markdown section: scaled by the table and no further
    assert explain == "kind_prior=flat"
    assert [u.path for u in out] == [u.path for u in page]
    assert [u.score for u in out] == pytest.approx(bounded)
    # a kind word past the opening names where the fault showed: it boosts no kind
    said = f"Which guide documents this? {_REPORT} The class that owns the entry is shared."
    assert _apply_kind_prior(page, said, table) == (out, "kind_prior=flat")
    # in the opening it is what the question asks for
    out, explain = _apply_kind_prior(page, f"Which guide documents the class? {_REPORT}", table)
    assert explain == "kind_prior=flat:structural=class_skeleton"
    assert out[0].symbol == "Entry" and out[1].score == 0.040
    # a documentation word past the opening names where the fault showed
    out, explain = _apply_kind_prior(page, f"{_REPORT} The guide says otherwise.", table)
    assert explain == "kind_prior=flat:functions_first"
    assert [u.path for u in out] == [page[0].path, page[2].path, page[3].path, page[1].path]


def test_a_reranker_or_the_structural_table_reads_a_kind_word_anywhere_in_a_report() -> None:
    page = [
        _u("src/cache/read.py", "function", 0.030, "read::lookup"),
        _u("src/cache/entry.py", "class_skeleton", 0.029, "Entry"),
    ]
    said = f"{_REPORT} The class that owns the entry is shared."
    for table, kw in (
        (_KIND_PRIOR_TABLES["flat"], {"reranked": True}),
        (_KIND_PRIOR_TABLES["structural"], {}),
    ):
        out, explain = _apply_kind_prior(page, said, table, **kw)
        assert explain.endswith(":structural=class_skeleton") and out[0].symbol == "Entry"


def test_a_report_that_names_a_line_chunked_file_skips_the_prior() -> None:
    # SQL, a config file, a document and a language with no parser (Kotlin): no language
    # parser cuts these extensions into functions
    page = [
        _u("deploy/chart/values.yaml", "other", 0.040),
        _u("server/cache/__init__.py", "other", 0.035),
        _u("server/cache/read.py", "function", 0.030, "read::lookup"),
        _u("schemas/migrations/0042_cache_version.sql", "other", 0.020),
        _u("server/cache/evict.py", "function", 0.010, "evict::sweep"),
    ]
    for name in (
        "values.yaml",
        "ci.yml",
        "schemas/migrations/0042_cache_version.sql",
        "pom.xml",
        "README.md",
        "MainActivity.kt",
    ):
        out, explain = _apply_kind_prior(
            page, f"{_REPORT} It is set in {name} here.", _KIND_PRIOR_TABLES["flat"]
        )
        assert out == page and explain == "kind_prior=flat:skip_file", name
    # with a parsed file beside it the report still names one that is not
    out, explain = _apply_kind_prior(
        page, f"{_REPORT} See read.py and values.yaml here.", _KIND_PRIOR_TABLES["flat"]
    )
    assert out == page and explain == "kind_prior=flat:skip_file"
    # those six extensions are the whole gate: the file-mention pattern, which every
    # question is read with, matches no other line-chunked one
    for name in ("pyproject.toml", "package.json", "tox.ini", "index.rst", "main.tf"):
        out, explain = _apply_kind_prior(
            page, f"{_REPORT} It is set in {name} here.", _KIND_PRIOR_TABLES["flat"]
        )
        assert explain == "kind_prior=flat:functions_first", name
        assert out[-1].path == "server/cache/__init__.py", name


def test_line_windows_keep_their_place_among_the_functions_of_other_files() -> None:
    # a namespace of a language with no parser: forty Kotlin line windows that match the
    # report, and three tooling functions that barely do
    table = _KIND_PRIOR_TABLES["flat"]
    windows = [_u(f"app/src/main/kotlin/ui/Screen{i}.kt", "other", 0.030) for i in range(40)]
    tools = [
        _u("scripts/release.sh", "function", 0.004, "publish"),
        _u("scripts/bump_version.py", "function", 0.004, "bump"),
        _u("tools/lint.py", "function", 0.004, "main"),
    ]
    out, explain = _apply_kind_prior([*windows, *tools], _REPORT, table)
    # no unit here is an outline or a module-level chunk of a file a parser cuts into
    # functions: the page is the one a shorter question gets
    assert (out, explain) == _apply_kind_prior([*windows, *tools], "stale query cache", table)
    assert explain == "kind_prior=flat"
    assert [u.kind for u in out] == ["other"] * 40 + ["function"] * 3
    assert out[0].score == pytest.approx(0.030 * table["other"])


@pytest.mark.parametrize(
    "paths",
    [
        ("schemas/migrations/0042_cache_version.sql", "deploy/values.yaml", "docs/cache.md"),
        ("app/Cache.kt", "ios/Cache.swift", "src/Cache.cs", "lib/cache.rb", "web/cache.php"),
        ("web/cache.css", "notes/cache.txt", "LICENSE", "pyproject.toml", "docs/index.rst"),
    ],
)
def test_a_pool_of_line_chunked_units_is_ranked_by_the_table(paths: tuple[str, ...]) -> None:
    table = _KIND_PRIOR_TABLES["default"]
    kinds = ("other", "comment_block", "file_header", "class_skeleton", "other")
    page = [_u(p, k, 0.040 - 0.005 * i) for i, (p, k) in enumerate(zip(paths, kinds, strict=False))]
    out, explain = _apply_kind_prior(page, _REPORT, table)
    assert (out, explain) == _apply_kind_prior(page, "stale query cache", table)
    assert explain == "kind_prior=default"
    # with a function in the pool they stay where the table scores them
    fn = _u("tools/lint.py", "function", 0.031, "main")
    out, explain = _apply_kind_prior([*page, fn], _REPORT, table)
    assert (out, explain) == _apply_kind_prior([*page, fn], "stale query cache", table)


def test_only_the_other_kinds_of_a_parsed_file_are_moved_behind_the_functions() -> None:
    table = _KIND_PRIOR_TABLES["flat"]
    page = [
        _u("app/ui/Screen.kt", "other", 0.040),
        _u("server/cache/__init__.py", "other", 0.038),
        _u("server/cache/read.py", "function", 0.030, "read::lookup"),
        _u("deploy/values.yaml", "other", 0.020),
        _u("server/cache/evict.py", "class_skeleton", 0.015, "Evictor"),
        _u("server/cache/evict.py", "function", 0.010, "evict::sweep"),
        _u("docs/cache.md", "comment_block", 0.008),
    ]
    out, explain = _apply_kind_prior(page, _REPORT, table)
    assert explain == "kind_prior=flat:functions_first"
    # the Kotlin window, the YAML window and the Markdown section at the table's score,
    # among the functions; the module-level chunk and the outline of the Python files
    # behind both functions, the best of them level with the lowest
    scale = 0.010 / (0.038 * table["other"])
    assert [(u.path, u.kind) for u in out] == [
        ("app/ui/Screen.kt", "other"),
        ("server/cache/read.py", "function"),
        ("deploy/values.yaml", "other"),
        ("server/cache/evict.py", "function"),
        ("server/cache/__init__.py", "other"),
        ("docs/cache.md", "comment_block"),
        ("server/cache/evict.py", "class_skeleton"),
    ]
    assert [u.score for u in out] == pytest.approx(
        [
            0.040 * table["other"],
            0.030,
            0.020 * table["other"],
            0.010,
            0.010,
            0.008 * table["comment_block"],
            0.015 * table["class_skeleton"] * scale,
        ],
        abs=1e-6,
    )
    # a stage that sorts by score serves the same order
    served, _ = _saturate_files(out, 0.0, 7)
    assert [u.unit_id for u in served] == [u.unit_id for u in out]


def test_no_other_unit_is_rounded_above_the_lowest_function() -> None:
    # reciprocal-rank sums as the ranking holds them with the fusion signals off: the
    # lowest function's score has more than six decimal places
    page = [
        _u("lint/checkers/classes.py", "class_skeleton", 1 / 61, "ClassChecker"),
        _u("lint/expand.py", "function", 1 / 62, "expand::is_ignored"),
        _u("lint/run.py", "function", 1 / 65, "run::main"),
    ]
    out, _ = _apply_kind_prior(page, _REPORT, _KIND_PRIOR_TABLES["flat"])
    assert out[2].kind == "class_skeleton" and out[2].score <= out[1].score == 1 / 65
    # a stage that sorts by score keeps both functions ahead
    served, _ = _saturate_files(out, 0.5, 3)
    assert [u.kind for u in served] == ["function", "function", "class_skeleton"]


def test_a_report_keeps_the_bounded_prior_without_a_table_or_before_a_reranker() -> None:
    page = _report_page()
    # the structural arm has no preference for functions to make strict
    out, explain = _apply_kind_prior(page, _REPORT, _KIND_PRIOR_TABLES["structural"])
    assert out == page and explain == "kind_prior=structural"
    # a reranker reads the first units and orders them itself
    table = _KIND_PRIOR_TABLES["default"]
    out, explain = _apply_kind_prior(page, _REPORT, table, reranked=True)
    assert explain == "kind_prior=default"
    assert [u.score for u in out] == pytest.approx(
        sorted((u.score * table[u.kind] for u in page), reverse=True)
    )


def test_a_report_with_no_function_or_nothing_else_is_ranked_by_the_table() -> None:
    table = _KIND_PRIOR_TABLES["default"]
    others = [u for u in _report_page() if u.kind != "function"]
    out, explain = _apply_kind_prior(others, _REPORT, table)
    # nothing was moved behind a function: the explanation names the table alone
    assert explain == "kind_prior=default"
    assert [u.score for u in out] == pytest.approx(
        sorted((u.score * table[u.kind] for u in others), reverse=True)
    )
    functions = [u for u in _report_page() if u.kind == "function"]
    assert _apply_kind_prior(functions, _REPORT, table) == (functions, "kind_prior=default")
    # a kind word in such a report still boosts nothing
    said = f"{_REPORT} The class that owns the entry is shared."
    assert _apply_kind_prior(others, said, table) == (out, "kind_prior=default")


def test_a_question_is_tokenized_once(monkeypatch) -> None:
    from server.code.app.search import priors

    calls: list[str] = []

    def counted(text: str) -> list[str]:
        calls.append(text)
        return code_tokens(text)

    monkeypatch.setattr(priors, "code_tokens", counted)
    table = _KIND_PRIOR_TABLES["flat"]
    for query in (
        _REPORT,
        f"Which guide documents this? {_REPORT}",
        "the class that caches marks",
        "how are parts loaded",
    ):
        calls.clear()
        priors._apply_kind_prior(_report_page(), query, table)
        assert calls == [query]


def test_saturation_keeps_a_files_best_function_first_and_a_named_class_its_place() -> None:
    page = [
        _u("db/models/base.py", "function", 0.050, "Model::save"),
        _u("db/migrations/initial.py", "class_skeleton", 0.045, "Migration"),
        _u("db/models/base.py", "function", 0.040, "Model::save_table"),
        _u("db/models/fields.py", "class_skeleton", 0.030, "CharField"),
        _u("db/models/query.py", "function", 0.010, "QuerySet::bulk_create"),
    ]
    ranked, _ = _apply_kind_prior(page, _REPORT, _KIND_PRIOR_TABLES["flat"])
    # the report names CharField: its skeleton is served after the first unit, at its score
    ranked = _place_definitions(ranked, [], [{"chunk_id": "db/models/fields.py:CharField"}])
    assert [u.symbol for u in ranked[:2]] == ["Model::save", "CharField"]
    assert ranked[1].score == ranked[0].score == 0.050
    # saturation halves the second unit of base.py and sorts by score: here that unit
    # still outscores the lowest function, so the skeleton the report does not name
    # stays behind every function
    served, _ = _saturate_files(ranked, 0.5, 5)
    assert [u.symbol for u in served] == [
        "Model::save",
        "CharField",
        "Model::save_table",
        "QuerySet::bulk_create",
        "Migration",
    ]
    # a file's second function that saturation takes below the lowest function is
    # served after the other kinds: only a file's best function is kept ahead of them
    page = [
        _u("db/models/base.py", "function", 0.050, "Model::save"),
        _u("db/migrations/initial.py", "class_skeleton", 0.045, "Migration"),
        _u("db/models/base.py", "function", 0.012, "Model::save_table"),
        _u("db/models/query.py", "function", 0.010, "QuerySet::bulk_create"),
    ]
    ranked, _ = _apply_kind_prior(page, _REPORT, _KIND_PRIOR_TABLES["flat"])
    served, _ = _saturate_files(ranked, 0.5, 4)
    assert [u.symbol for u in served] == [
        "Model::save",
        "QuerySet::bulk_create",
        "Migration",
        "Model::save_table",
    ]


@pytest.mark.parametrize(
    "q,kind",
    [
        ("the class that caches marks", "class_skeleton"),
        ("the struct holding merge tree settings", "class_skeleton"),
        ("function that parses a query", "function"),
        ("the method that accounts an allocation", "function"),
        ("the method of the class that owns parts", "class_skeleton"),
        ("how does the query cache work", ""),
    ],
)
def test_structural_kind(q: str, kind: str) -> None:
    assert structural_kind(code_tokens(q)) == kind


def test_structural_phrasing_prefers_named_kind_instead_of_table() -> None:
    header = _u("src/Storages/MarkCache.h", "file_header", 0.030)
    skel = _u("src/Storages/MarkCache.h", "class_skeleton", 0.029, "DB::MarkCache")
    fn = _u("src/Storages/MergeTree/MergeTreeMarksLoader.cpp", "function", 0.030)
    out, explain = _apply_kind_prior(
        [header, fn, skel], "the class that caches marks", _KIND_PRIOR_TABLES["default"]
    )
    assert out[0].kind == "class_skeleton"
    assert out[0].score == pytest.approx(0.029 * (1 + _STRUCTURAL_KIND_BOOST))
    # the table did NOT apply: header and function keep their fused scores
    assert {u.kind: u.score for u in out[1:]} == {"file_header": 0.030, "function": 0.030}
    assert explain == "kind_prior=default:structural=class_skeleton"


def test_structural_arm_is_identity_without_phrasing() -> None:
    header = _u("src/A.h", "file_header", 0.032)
    impl = _u("src/A.cpp", "function", 0.030)
    out, explain = _apply_kind_prior(
        [header, impl], "how are parts loaded", _KIND_PRIOR_TABLES["structural"]
    )
    assert [u.score for u in out] == [0.032, 0.030]
    assert explain == "kind_prior=structural"
    out, explain = _apply_kind_prior(
        [header, impl], "the function that loads parts", _KIND_PRIOR_TABLES["structural"]
    )
    assert out[0].kind == "function"
    assert explain == "kind_prior=structural:structural=function"


def test_ties_keep_fused_order() -> None:
    a = _u("src/X.cpp", "function", 0.030, "X::a")
    b = _u("src/Y.cpp", "function", 0.030, "Y::b")
    out, _ = _apply_kind_prior([a, b], "zzz qqq", _KIND_PRIOR_TABLES["default"])
    assert [u.symbol for u in out] == ["X::a", "Y::b"]


def test_empty_input_is_noop() -> None:
    assert _apply_kind_prior([], "anything", _KIND_PRIOR_TABLES["default"]) == (
        [],
        "kind_prior=default",
    )


def test_request_model_accepts_arm_names() -> None:
    from server.code.api.models_search import CodeSearchInput

    assert CodeSearchInput(org="o", namespace="n", query="q").kind_prior is None
    assert (
        CodeSearchInput(org="o", namespace="n", query="q", kind_prior="flat").kind_prior == "flat"
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CodeSearchInput(org="o", namespace="n", query="q", kind_prior="loud")


def test_memo_key_covers_the_arm() -> None:
    from server.code.app.search_memo import _SHAPING_FIELDS

    assert "kind_prior" in _SHAPING_FIELDS
