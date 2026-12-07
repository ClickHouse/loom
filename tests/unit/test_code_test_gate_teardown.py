"""code.test_gate's `must_run` at one hop and never through a teardown, and the compiler
tier's calls that the parser tier holds in another definition than the one they are given
to."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index import test_gate as tg
from tests.unit.test_code_test_gate import _DIFF, _edge, _gate, _node, _Repo, _sym, _touched
from tests.unit.test_code_test_gate import intel as intel  # the handler tests take it


@pytest.mark.parametrize(
    ("name", "teardown"),
    [
        ("Suite_case_Test::~Suite_case_Test", True),
        ("DB::Env::~Env", True),
        ("tests.test_cache::CacheTest::tearDown", True),
        ("CacheTest.tearDownClass", True),
        ("Fixture::TearDown", True),
        ("Fixture::TearDownTestSuite", True),
        ("Pool::TearDownReleasesConnections", False),
        ("Socket::tearDownClosesSocket", False),
        ("TestCache::teardown_method", True),
        ("teardown_module", True),
        ("Handle::__del__", True),
        ("CacheTest::tearDownAfterClass", True),
        ("tests.test_db.tearDownModule", True),
        ("Fixture::TearDownTestCase", True),
        ("teardown_function", True),
        ("TestCache::teardown_class", True),
        ("Spec::teardown", True),
        ("Spec::tear_down", True),
        ("CacheSuite.TearDownTest", True),
        ("CacheSuite.TearDownSuite", True),
        ("CacheSuite.TearDownSubTest", True),
        ("CacheSuite.TearDownTestsFlush", False),
        ("teardown_suite", True),
        ("cache::afterEach", True),
        ("cache::afterAll", True),
        ("cache::after", True),
        ("cache::test_after_close_flushes", False),
        ("cache::afterwards", False),
        ("Suite.AfterTest", True),
        ("fakeClock.After", False),
        ("oneTimeTearDown", True),
        ("teardown_file", True),
        ("Repo::~Repo", True),
        ("CacheTest::asyncTearDown", True),
        ("CacheTest::test_teardown_flushes", False),
        ("Suite_case_Test::TestBody", False),
        ("DB::Env::Env", False),
        ("tear", False),
        ("", False),
    ],
)
def test_a_teardown_is_known_by_its_languages_rule(name: str, teardown: bool) -> None:
    assert tg.is_teardown(name, "test/cache.test.ts") is teardown


def test_a_javascript_hook_name_is_a_teardown_in_a_javascript_file_alone() -> None:
    assert tg.is_teardown("cache::afterEach", "src/cache.spec.js")
    assert not tg.is_teardown("after", "tests/test_cache.py")
    assert not tg.is_teardown("cache::afterAll", "cache_test.go")


def test_only_a_test_that_uses_the_change_itself_says_must_run() -> None:
    """A test that uses a touched definition at one hop says `must_run`; a teardown that
    does, or a test two hops away, is a lead. A coverage run or a changed test file makes a
    row `must_run` whatever its call chains are."""
    inp = tg.GateInputs(
        changed_paths=["lib/cache.py"],
        touched=[_touched("s1", "lib/cache.py", "Cache::close")],
        impacted={
            "d": _node("CacheTest::tearDown", "tests/test_cache.py", 1, ["s1"], teardown=True),
            "t": _node("test_close", "tests/test_close.py", 1, ["s1"]),
            "h": _node("open_cache", "tests/test_far.py", 1, ["s1"]),
            "u": _node("test_far", "tests/test_far.py", 2, ["s1"], callees=["h"]),
        },
        test_map=[],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/test_close.py", True),
        ("tests/test_far.py", False),
        ("tests/test_cache.py", False),
    ]
    # a test that uses the change through a helper leads a teardown
    assert g.tests[1]["evidence"] == "test_far reaches the change in 2 hop(s)"
    assert g.must_run_total == 1
    # the brief's run_first lists the one test tied to the change and counts the leads
    out = tg.run_first(g.tests, tests_total=g.tests_total, must_run_total=1, tests_unnamed=0)
    assert [t["test_path"] for t in out["tests"]] == ["tests/test_close.py"]
    assert out["others_left_out"] == 2
    # a coverage run and a changed test file keep their rows `must_run`
    measured = tg.build_gate(
        tg.GateInputs(
            changed_paths=["lib/cache.py", "tests/test_far.py"],
            touched=inp.touched,
            impacted=inp.impacted,
            test_map=[],
            coverage=[{"test_path": "tests/test_cache.py", "roots": ["s1"], "confidence": 0.5}],
        )
    )
    assert [(r["test_path"], r["why"], r["must_run"]) for r in measured.tests] == [
        ("tests/test_far.py", "changed_test", True),
        ("tests/test_cache.py", "coverage", True),
        ("tests/test_close.py", "static_call", True),
    ]


def _parser(sid: str, name: str, path: str, start: int, end: int, kind: str) -> dict[str, Any]:
    return {**_sym(sid, name, path, start, end, kind=kind), "tier": "treesitter"}


class _TeardownRepo(_Repo):
    """`_Repo` with parser-tier rows of the test files, read with `source_only`, and the
    nodes' own rows by id: one per id, a `compiled` row before a `parser` one, as the
    store keeps one row across the tiers."""

    def __init__(self) -> None:
        super().__init__()
        self.map_rows = []
        self.parser: list[dict[str, Any]] = []
        self.compiled: list[dict[str, Any]] = []
        self.parser_reads: list[list[str]] = []

    def at(self, sid: str, start: int) -> None:
        """Set node `sid`'s compiler-tier row to start on line `start`."""
        self.compiled.append(_sym(sid, sid, "-", start, start))

    async def symbols_by_ids(self, org, ns, symbol_ids):
        rows: dict[str, dict[str, Any]] = {}
        for r in [*self.compiled, *self.parser]:
            if r["symbol_id"] in symbol_ids:
                rows.setdefault(r["symbol_id"], r)
        return list(rows.values())

    async def functions_for_paths(self, org, ns, paths, *, kinds=(), source_only=False, **kw):
        if not source_only:
            return await super().functions_for_paths(org, ns, paths, kinds=kinds, **kw)
        self.parser_reads.append(sorted(paths))
        return [r for r in self.parser if r["path"] in paths and r["kind"] in kinds]


def _at(edge: dict[str, Any], line: int) -> dict[str, Any]:
    return {**edge, "line": line}


async def test_a_call_the_compiler_gives_to_a_destructor_is_the_test_bodys(intel) -> None:
    """A C++ test macro declares a class, its destructor and its test body on one line, and
    the compiler tier gives the body's calls to the destructor. The parser tier holds the
    call in the test, so the test says `must_run` under its own name; a destructor whose
    own body holds the call is a teardown, and one whose call no parser row holds keeps
    the compiler tier's attribution and stays a test."""
    repo = _TeardownRepo()
    repo.callers = {
        "sA": [
            _at(_edge("d1", "sA", "Parts_x_Test::~Parts_x_Test", "src/tests/gtest_parts.cpp"), 14),
            _at(_edge("d2", "sA", "Env::~Env", "src/tests/gtest_env.cpp"), 33),
            _at(_edge("d3", "sA", "Bare_y_Test::~Bare_y_Test", "src/tests/gtest_bare.cpp"), 9),
            _at(
                _edge(
                    "d4",
                    "sA",
                    "Pool_TearDown_Test::~Pool_TearDown_Test",
                    "src/tests/gtest_pool.cpp",
                ),
                5,
            ),
        ]
    }
    repo.parser = [
        _parser("p1", "Parts::x", "src/tests/gtest_parts.cpp", 12, 20, "test"),
        _parser("p2", "Env::~Env", "src/tests/gtest_env.cpp", 31, 35, "function"),
        _parser("p3", "Env::reset", "src/tests/gtest_env.cpp", 37, 40, "function"),
        # a file the parser tier holds, though no row of it holds the call's line
        _parser("p4", "Bare::~Bare", "src/tests/gtest_bare.cpp", 20, 25, "function"),
        # a test named as a teardown hook is a test
        _parser("p5", "Pool::TearDown", "src/tests/gtest_pool.cpp", 3, 9, "test"),
    ]
    for sid, start in (("d1", 12), ("d2", 31), ("d3", 7), ("d4", 3)):
        repo.at(sid, start)
    out = await _gate(intel, repo, diff=_DIFF, depth=1)
    rows = {t["test_path"]: t for t in out.tests}
    assert rows["src/tests/gtest_parts.cpp"]["must_run"] is True
    assert (
        rows["src/tests/gtest_parts.cpp"]["evidence"] == "Parts::x reaches the change in 1 hop(s)"
    )
    assert rows["src/tests/gtest_env.cpp"]["must_run"] is False
    assert rows["src/tests/gtest_bare.cpp"]["must_run"] is True
    assert rows["src/tests/gtest_bare.cpp"]["evidence"].startswith("Bare_y_Test::~Bare_y_Test ")
    assert rows["src/tests/gtest_pool.cpp"]["must_run"] is True
    assert rows["src/tests/gtest_pool.cpp"]["evidence"].startswith("Pool::TearDown ")
    assert out.must_run_total == 3
    # one read of the parser tier, for the files of the nodes named as a teardown
    assert repo.parser_reads == [
        [
            "src/tests/gtest_bare.cpp",
            "src/tests/gtest_env.cpp",
            "src/tests/gtest_parts.cpp",
            "src/tests/gtest_pool.cpp",
        ]
    ]


async def test_a_python_teardown_method_ties_no_test_in_any_layout(intel) -> None:
    """A `lib/` module with its tests under `t/`: a file whose test calls the changed method
    says `must_run` under that test's name though its unittest `tearDown` calls it too, a
    file whose only use is the `tearDown` is a lead, and a walk that reaches no teardown
    reads no parser rows."""
    repo = _TeardownRepo()
    repo.symbols = [_sym("sA", "lib.cache::Cache::close", "lib/cache.py", 10, 20)]
    repo.callers = {
        "sA": [
            {
                **_at(_edge("td", "sA", "t.test_cache::CacheTest::tearDown", "t/test_cache.py"), 8),
                "tier": "treesitter",
            },
            {
                **_at(
                    _edge("tc", "sA", "t.test_cache::CacheTest::test_close", "t/test_cache.py"),
                    12,
                ),
                "tier": "treesitter",
            },
            {
                **_at(_edge("tw", "sA", "t.test_warm::test_warm_close", "t/test_warm.py"), 4),
                "tier": "treesitter",
            },
        ]
    }
    repo.parser = [
        _parser("td", "t.test_cache::CacheTest::tearDown", "t/test_cache.py", 7, 9, "function"),
        _parser("tc", "t.test_cache::CacheTest::test_close", "t/test_cache.py", 11, 14, "function"),
    ]
    diff = """diff --git a/lib/cache.py b/lib/cache.py
--- a/lib/cache.py
+++ b/lib/cache.py
@@ -12,3 +12,4 @@ def close(self):
+        self.flush()
"""
    out = await _gate(intel, repo, diff=diff, depth=1)
    rows = {t["test_path"]: t for t in out.tests}
    # the file's row names its test that calls the change, not its teardown
    assert rows["t/test_cache.py"]["must_run"] is True
    assert rows["t/test_cache.py"]["evidence"].startswith("t.test_cache::CacheTest::test_close ")
    assert rows["t/test_warm.py"]["must_run"] is True
    assert repo.parser_reads == [["t/test_cache.py"]]
    only_teardown = _TeardownRepo()
    only_teardown.symbols, only_teardown.parser = repo.symbols, repo.parser
    only_teardown.callers = {"sA": repo.callers["sA"][:1]}
    alone = await _gate(intel, only_teardown, diff=diff, depth=1)
    assert [(t["test_path"], t["must_run"]) for t in alone.tests] == [("t/test_cache.py", False)]
    none = _TeardownRepo()
    none.symbols = repo.symbols
    none.callers = {"sA": repo.callers["sA"][2:]}
    await _gate(intel, none, diff=diff, depth=1)
    assert none.parser_reads == []


def test_a_file_whose_test_uses_the_change_through_a_helper_is_no_teardown_row() -> None:
    """A file with a teardown and a test that uses the change through a helper names the
    test, and ranks among the leads that use the change through a helper."""
    inp = tg.GateInputs(
        changed_paths=["lib/cache.py"],
        touched=[_touched("s1", "lib/cache.py", "Cache::close")],
        impacted={
            "d": _node("CacheTest::tearDown", "tests/test_cache.py", 1, ["s1"], teardown=True),
            "h": _node("_make", "tests/test_cache.py", 1, ["s1"]),
            "x": _node("CacheTest::test_x", "tests/test_cache.py", 2, ["s1"], callees=["h"]),
            "o": _node("Other::tearDown", "tests/test_other.py", 1, ["s1"], teardown=True),
        },
        test_map=[],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/test_cache.py", False),
        ("tests/test_other.py", False),
    ]
    assert g.tests[0]["evidence"] == "CacheTest::test_x reaches the change in 2 hop(s)"


async def test_a_teardown_named_node_with_a_call_in_a_test_body_is_that_test(intel) -> None:
    """A node whose calls the parser tier holds partly in a teardown and partly in a test
    body is the test, named by the body, though a function nested in the body holds the
    line; a function nested in a teardown is the teardown's."""
    repo = _TeardownRepo()
    path = "src/tests/gtest_split.cpp"
    repo.callers = {
        "sA": [
            _at(_edge("d1", "sA", "Split_x_Test::~Split_x_Test", path), 4),
            _at(_edge("d1", "sA", "Split_x_Test::~Split_x_Test", path), 14),
        ]
    }
    repo.parser = [
        _parser("p1", "Split::~Split", path, 2, 6, "function"),
        _parser("p2", "Split::x", path, 10, 20, "test"),
        _parser("p3", "Split::x::check", path, 13, 15, "function"),
    ]
    repo.at("d1", 10)
    out = await _gate(intel, repo, diff=_DIFF, depth=1)
    [row] = out.tests
    assert row["must_run"] is True
    assert row["evidence"] == "Split::x reaches the change in 1 hop(s)"
    nested = _TeardownRepo()
    nested.callers = {"sA": [_at(_edge("d1", "sA", "Split::TearDown", path), 4)]}
    nested.at("d1", 2)
    nested.parser = [
        _parser("p1", "Split::TearDown", path, 2, 8, "function"),
        _parser("p2", "Split::TearDown::release", path, 3, 5, "function"),
    ]
    [alone] = (await _gate(intel, nested, diff=_DIFF, depth=1)).tests
    assert alone["must_run"] is False


async def test_a_teardowns_call_of_a_helper_leaves_it_a_teardown(intel) -> None:
    """Only a node's direct uses of the change decide whether it is a teardown: a fixture's
    `TearDown` that calls the changed function, and whose call of a helper of the change no
    parser row holds (a member initialiser the compiler tier gives to it), is a lead."""
    repo = _TeardownRepo()
    path = "src/tests/gtest_fx.cpp"
    repo.callers = {
        "sA": [
            _at(_edge("d1", "sA", "Fx::TearDown", path), 4),
            _at(_edge("h", "sA", "makeCtx", "src/ctx.cpp"), 3),
        ],
        "h": [_at(_edge("d1", "h", "Fx::TearDown", path), 9)],
    }
    repo.parser = [_parser("p1", "Fx::TearDown", path, 2, 6, "function")]
    repo.at("d1", 2)
    out = await _gate(intel, repo, diff=_DIFF, depth=2)
    rows = {t["test_path"]: t for t in out.tests}
    assert rows[path]["must_run"] is False
    assert out.must_run_total == 0


async def test_a_teardowns_override_of_the_change_places_no_line(intel) -> None:
    """A use that sets no `direct` (an override of a touched definition) is no use the
    parser tier checks: a test macro's destructor that only overrides the change names no
    definition its line falls in."""
    repo = _TeardownRepo()
    path = "src/tests/gtest_ov.cpp"
    repo.callers = {
        "sA": [
            _at(_edge("d1", "sA", "Ov_x_Test::~Ov_x_Test", path, kind="overrides"), 14),
            _at(_edge("t1", "sA", "Ov::y", path), 30),
        ]
    }
    repo.parser = [
        _parser("p1", "Ov::x", path, 12, 20, "test"),
        _parser("p2", "Ov::y", path, 28, 34, "test"),
    ]
    out = await _gate(intel, repo, diff=_DIFF, depth=1)
    assert repo.parser_reads == []
    [row] = out.tests
    assert row["evidence"].startswith("Ov::y ")


def test_a_teardown_that_uses_the_change_through_a_helper_ranks_with_the_helper_users() -> None:
    """A teardown the parser tier did not confirm, which reaches the change through a
    helper, ranks among the leads that use the change through one, ahead of a chain of
    two calls through source code."""
    inp = tg.GateInputs(
        changed_paths=["lib/cache.py"],
        touched=[_touched("s1", "lib/cache.py", "Cache::close")],
        impacted={
            "h": _node("_cleanup", "tests/test_cache.py", 1, ["s1"]),
            "d": _node("CacheTest::tearDown", "tests/test_cache.py", 2, ["s1"], callees=["h"]),
            "x": _node("lib.pool::drain", "lib/pool.py", 1, ["s1"]),
            "c": _node("test_drain", "tests/test_pool.py", 2, ["s1"], callees=["x"]),
        },
        test_map=[],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/test_cache.py", False),
        ("tests/test_pool.py", False),
    ]
    assert g.tests[0]["evidence"] == "CacheTest::tearDown reaches the change in 2 hop(s)"


async def test_a_teardown_named_node_with_a_use_no_parser_row_holds_stays_a_test(intel) -> None:
    """A node with one direct use in a parser-tier teardown and one in no parser row keeps
    the compiler tier's attribution: it is a test under its own name, with no `caller`."""
    repo = _TeardownRepo()
    path = "src/tests/gtest_mixed.cpp"
    repo.callers = {
        "sA": [
            _at(_edge("d1", "sA", "Mixed_x_Test::~Mixed_x_Test", path), 4),
            _at(_edge("d1", "sA", "Mixed_x_Test::~Mixed_x_Test", path), 40),
        ]
    }
    repo.parser = [_parser("p1", "Mixed::~Mixed", path, 2, 6, "function")]
    repo.at("d1", 2)
    out = await _gate(intel, repo, diff=_DIFF, depth=1)
    [row] = out.tests
    assert row["must_run"] is True
    assert row["evidence"] == "Mixed_x_Test::~Mixed_x_Test reaches the change in 1 hop(s)"


def test_of_two_parser_rows_of_one_span_holding_a_line_the_later_one_holds_it() -> None:
    """The later of two equal spans is the inner one of an overlap; a line no row holds has
    no owner."""
    from server.code.app.symbol.test_links import _owner_for_test

    rows = [
        _parser("p1", "A::a", "t.cpp", 10, 20, "function"),
        _parser("p2", "A::b", "t.cpp", 12, 22, "function"),
    ]
    assert _owner_for_test(rows, 15)["qualified_name"] == "A::b"
    assert _owner_for_test(rows, 30) is None


async def test_a_parser_row_starting_off_the_nodes_line_decides_no_use(intel) -> None:
    """The parser tier can hold a test file at a later revision than the compiler tier. A
    fixture's `TearDown` grew since the compiler ran and now spans the line the compiler
    gave to a test macro's destructor: the row starts off the destructor's line, so the
    node keeps the compiler tier's attribution and stays a test under its own name. The
    same holds for a plain function the compiler tier does not index. A test row that
    starts on the macro's line names the test."""
    repo = _TeardownRepo()
    path = "src/tests/gtest_fx.cpp"
    repo.callers = {"sA": [_at(_edge("d1", "sA", "Fx_a_Test::~Fx_a_Test", path), 34)]}
    repo.at("d1", 32)
    repo.parser = [
        _parser("p1", "Fx::TearDown", path, 20, 36, "function"),
        _parser("p2", "Fx::a", path, 38, 42, "test"),
    ]
    [row] = (await _gate(intel, repo, diff=_DIFF, depth=1)).tests
    assert row["must_run"] is True
    assert row["evidence"] == "Fx_a_Test::~Fx_a_Test reaches the change in 1 hop(s)"
    repo.parser = [_parser("p1", "makeFixture", path, 33, 36, "function")]
    [plain] = (await _gate(intel, repo, diff=_DIFF, depth=1)).tests
    assert plain["evidence"] == "Fx_a_Test::~Fx_a_Test reaches the change in 1 hop(s)"
    repo.parser = [_parser("p2", "Fx::a", path, 32, 36, "test")]
    [named] = (await _gate(intel, repo, diff=_DIFF, depth=1)).tests
    assert named["evidence"] == "Fx::a reaches the change in 1 hop(s)"
    # a node with no row of its own (one past the read's cap) keeps its name
    repo.compiled = []
    [unread] = (await _gate(intel, repo, diff=_DIFF, depth=1)).tests
    assert unread["must_run"] is True
    assert unread["evidence"] == "Fx_a_Test::~Fx_a_Test reaches the change in 1 hop(s)"
