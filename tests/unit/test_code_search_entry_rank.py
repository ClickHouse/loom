"""Search demotes TypeScript tests and benchmarks, and a tour starts at package entries."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.code.app.search import entries, search
from server.code.app.search.entries import lead_manifest_paths, lead_units, repository_name
from server.code.app.search.priors import (
    _apply_fusion_signals,
    _noise_path,
    is_orientation_query,
)
from server.code.domain import deadline
from server.code.domain.index.package_entries import (
    grouped_entry_candidates,
    ordered_lead_groups,
)
from server.code.domain.units import CodeUnit
from server.observability import degradations
from server.settings import settings
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row


def _u(path: str, score: float = 0.03, symbol: str = "") -> CodeUnit:
    return CodeUnit(path=path, score=score, symbol=symbol)


def test_typescript_tests_benchmarks_and_bench_files_are_noise() -> None:
    assert _noise_path("packages/zod/src/v4/classic/tests/grid.test.ts", prose=True)
    assert _noise_path("src/__tests__/parse.spec.ts", prose=True)
    assert _noise_path("src/__mocks__/fs.ts", prose=True)
    assert _noise_path("bench/string.ts", prose=True)
    assert _noise_path("packages/zod/src/v4/classic/parse.bench.ts", prose=True)
    assert _noise_path("src/widget.stories.tsx", prose=True)
    assert _noise_path("src/check.test-d.ts", prose=True)
    assert not _noise_path("ci/workflows/pull_request.py", prose=True)
    assert not _noise_path("src/index.ts", prose=True)
    assert not _noise_path("docs/_ext/retry_directive.py", prose=True)
    assert not _noise_path("src/benchmark.ts", prose=True)


def test_orientation_queries_are_the_tour_and_the_start() -> None:
    assert is_orientation_query("Where does this codebase start?")
    assert is_orientation_query("Give me a tour of this codebase")
    assert not is_orientation_query("how does zod parse a schema")
    assert not is_orientation_query("safeParse")
    assert not is_orientation_query("where is the cache documentation")
    assert not is_orientation_query("how are the tests organized")
    assert not is_orientation_query("give me a tour of how parse works")
    assert not is_orientation_query("walk me through the parse function")
    assert is_orientation_query("walk me through this codebase")
    assert is_orientation_query("How is the project organized?")
    assert is_orientation_query("Where is the entry point for this repository?")
    assert is_orientation_query("Could you give me an overview of the repo?")
    assert not is_orientation_query("where does the timer start?")
    assert not is_orientation_query("where does this project start its timer?")
    assert not is_orientation_query("how does this repo start the web server?")
    assert not is_orientation_query("walk me through this project's parser")
    assert not is_orientation_query("where is the cache entry created?")
    assert not is_orientation_query("give me an overview of parse in this repo")
    assert not is_orientation_query("walk me through this project's benchmark suite")


def test_tests_benchmarks_lockfiles_and_workflows_fall_below_source() -> None:
    impl = _u("packages/zod/src/v4/core/schemas.ts", symbol="zod::ZodType::_parse")
    test = _u("packages/zod/src/v4/classic/tests/grid.test.ts")
    bench = _u("bench/string.ts")
    lock = _u("package-lock.json")
    workflow = _u(".github/workflows/ci.yml")
    out = _apply_fusion_signals([test, bench, lock, workflow, impl], "how does zod parse a schema")
    assert out[0].path == impl.path
    by_path = {unit.path: unit.score for unit in out}
    assert by_path[test.path] < by_path[impl.path]
    assert by_path[bench.path] < by_path[impl.path]
    assert by_path[lock.path] < by_path[impl.path] * 0.5
    assert by_path[workflow.path] < by_path[impl.path]


def test_a_tour_ranks_licenses_locales_and_scripts_below_source() -> None:
    impl = _u("packages/zod/src/index.ts", 0.02)
    license_file = _u("LICENSE", 0.03)
    locale = _u("packages/zod/src/v4/locales/sk.ts", 0.03)
    script = _u("scripts/triage-signal.ts", 0.03)
    out = _apply_fusion_signals(
        [license_file, locale, script, impl], "Give me a tour of this codebase"
    )
    scores = {unit.path: unit.score for unit in out}
    assert scores[impl.path] > scores[license_file.path]
    assert scores[impl.path] > scores[locale.path]
    assert scores[impl.path] > scores[script.path]
    plain = _apply_fusion_signals([license_file, impl], "how does zod parse a schema")
    assert plain[0].path == license_file.path


def test_a_named_symbol_outranks_a_close_match() -> None:
    parse = _u("packages/zod/src/v4/core/schemas.ts", 0.90, symbol="zod::ZodType::_parse")
    adapter = _u("packages/zod/src/v4/core/to-json-schema.ts", 1.0, symbol="toJSONSchema")
    out = _apply_fusion_signals([adapter, parse], "how does zod parse a schema")
    assert out[0].path == parse.path


def test_an_entry_file_wins_a_close_call_and_a_test_query_keeps_its_tests() -> None:
    entry = _u("packages/zod/src/index.ts", 0.90)
    other = _u("packages/zod/src/v4/core/util.ts", 1.0)
    out = _apply_fusion_signals(
        [other, entry],
        "how does zod parse a schema",
        entry_paths=frozenset({entry.path}),
    )
    assert out[0].path == entry.path
    test = _u("src/__tests__/parse.test.ts", 0.03)
    impl = _u("src/parse.ts", 0.03)
    kept = _apply_fusion_signals([test, impl], "where are the tests for parse")
    assert {unit.path: unit.score for unit in kept}[test.path] >= test.score


def test_a_docs_question_keeps_the_docs_tree() -> None:
    page = _u("docs/guide/install.md", 0.031)
    impl = _u("src/index.ts", 0.030)
    out = _apply_fusion_signals([impl, page], "where is the documentation", prose_penalty=0.25)
    assert out[0].path == page.path


def test_package_entries_lead_with_the_root_and_published_packages() -> None:
    root = json.dumps(
        {
            "name": "zod",
            "private": True,
            "exports": {".": {"types": "./src/index.d.ts", "import": "./src/index.ts"}},
            "bin": {"zod": "./src/cli.ts"},
        }
    )
    published = json.dumps({"name": "mini", "exports": {".": "./src/index.ts"}})
    hidden = json.dumps({"name": "internal", "private": True, "main": "./src/secret.ts"})
    manifests = [
        ("packages/mini/package.json", published),
        ("packages/internal/package.json", hidden),
        ("package.json", root),
        ("node_modules/left/package.json", published),
    ]
    groups = grouped_entry_candidates(manifests)
    assert [path for path, _cands in groups] == ["package.json", "packages/mini/package.json"]
    flat = [candidate for _, candidates in groups for candidate in candidates]
    assert "src/index.ts" in flat
    assert "src/cli.ts" in flat
    assert "packages/mini/src/index.ts" in flat
    assert "packages/internal/src/secret.ts" not in flat
    assert flat.index("src/index.ts") < flat.index("src/index.d.ts")


def test_an_unnamed_root_leads_with_the_package_the_repository_is_named_for() -> None:
    root = json.dumps({"private": True})
    mini = json.dumps({"name": "mini", "exports": {".": "./src/index.ts"}})
    bench = json.dumps({"name": "bench", "exports": {".": "./index.ts"}})
    zod = json.dumps(
        {
            "name": "zod",
            "exports": {
                ".": {
                    "@zod/source": "./src/index.ts",
                    "types": "./index.d.cts",
                    "import": "./index.js",
                }
            },
        }
    )
    groups = ordered_lead_groups(
        [
            ("packages/mini/package.json", mini),
            ("packages/bench/package.json", bench),
            ("packages/zod/package.json", zod),
            ("package.json", root),
        ],
        preferred="colinhacks/zod",
    )
    assert [path for path, _cands in groups] == ["packages/zod/package.json"]
    assert groups[0][1][0] == "packages/zod/src/index.ts"


def test_the_root_and_named_package_are_read_ahead_of_a_full_page() -> None:
    listed = [f"apps/pkg{i}/package.json" for i in range(40)]
    listed.append("node_modules/left/package.json")
    paths = lead_manifest_paths(listed, "zod")
    assert paths[0] == "package.json"
    assert "packages/zod/package.json" in paths[:5]
    assert all("node_modules" not in path for path in paths)


def test_the_lead_uses_the_repository_of_the_searched_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.code.domain.index import repos

    def entries() -> list[SimpleNamespace]:
        return [
            SimpleNamespace(org="acme", namespace="code-other", repo="acme/other"),
            SimpleNamespace(org="acme", namespace="code-zod", repo="colinhacks/zod"),
        ]

    monkeypatch.setattr(repos, "configured_repos", entries)
    assert repository_name("acme", "code-zod") == "zod"
    assert repository_name("acme", "missing") == ""


def test_an_orientation_lead_puts_the_entry_ahead_of_a_higher_score() -> None:
    entry = _u("src/index.ts", 0.2)
    bench = _u("bench/string.ts", 0.9)
    out = lead_units(["src/index.ts"], [bench, entry])
    assert [unit.path for unit in out] == ["src/index.ts", "bench/string.ts"]
    assert out[0].score > out[1].score


def test_a_lead_injects_nothing_when_the_repository_names_no_entry() -> None:
    bench = _u("bench/string.ts", 0.9)
    assert lead_units([], [bench]) == [bench]


@pytest.mark.parametrize(
    ("query", "path"),
    [
        ("where are the benchmarks", "bench/string.ts"),
        ("how do I run the benchmark", "src/string.bench.ts"),
        ("where are the lockfiles", "package-lock.json"),
        ("how do I use src/string.spec.ts", "src/string.spec.ts"),
        ("how do I use src/widget.spec.jsx", "src/widget.spec.jsx"),
        ("explain src/widget.spec.jsx.", "src/widget.spec.jsx"),
        ("explain styles.css", "website/styles.css"),
        ("explain index.html", "website/index.html"),
        ("explain Card.vue", "website/Card.vue"),
        ("explain intro.mdx", "website/intro.mdx"),
        ("explain website/styles.css", "website/styles.css"),
        ("explain website/index.html", "website/index.html"),
        ("explain `docs/sidebar.mdx`", "docs/sidebar.mdx"),
        ("explain src/check.bench.mjs", "src/check.bench.mjs"),
        ("describe src/widget.spec.cjs", "src/widget.spec.cjs"),
        ("why did go.sum change?", "go.sum"),
        ("explain package-lock.json", "package-lock.json"),
        ("how do I encode a frame", "src/to-wire.ts"),
    ],
)
def test_explicit_or_implementation_files_keep_their_rank(query: str, path: str) -> None:
    target, other = _u(path, 1.0), _u("src/other.ts", 0.95)
    assert _apply_fusion_signals([target, other], query)[0].path == path


class _Packages(ChunkRepo):
    head = "first"
    manifest_reads = 0
    failed = False

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head

    async def live_paths_named(self, org: str, ns: str, name: str, limit: int) -> list[str]:
        return ["package.json"] + [f"packages/pkg{i}/package.json" for i in range(limit - 1)]

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths) & {f"src/{self.head}.ts", "src/parse.ts"}

    async def chunks_for_paths(
        self, org: str, ns: str, model: str, paths: list[str], *, per_path: int
    ) -> list[dict[str, Any]]:
        if model != "twin":
            return []
        if "package.json" in paths:
            self.manifest_reads += 1
            return [
                {
                    "path": "package.json",
                    "kind": "other",
                    "end_line": 1,
                    "content": '{"exports":\n… continued at line 2\n',
                },
                {"path": "package.json", "content": f'"./src/{self.head}.ts"' + "}"},
            ]
        if self.failed:
            raise RuntimeError("entry read failed")
        path = f"src/{self.head}.ts"
        if path not in paths:
            return []
        return [{**chunk_row("entry", path, "main", 1), "content": 'export * from "./parse";'}]


@pytest.fixture
def packages(monkeypatch: pytest.MonkeyPatch) -> _Packages:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    entries._CACHE.clear()
    return _Packages()


async def _tour(
    repo: Any,
    *,
    model: str = "twin",
    query: str = "where does this codebase start?",
    **options: Any,
) -> list[str]:
    result = await search(
        repo,
        "acme",
        "code-entry",
        query=query,
        embedding_model=model,
        embedder=Embedder(),
        rerank_endpoint="none",
        **options,
    )
    return [unit.path for unit in result.units]


async def test_a_tour_does_not_turn_an_empty_search_into_a_match(packages: _Packages) -> None:
    packages.rows = ()
    assert await _tour(packages) == []
    assert packages.manifest_reads == 0


async def test_a_ci_observation_does_not_fetch_package_entries(packages: _Packages) -> None:
    packages.rows = (chunk_row("a", "src/parse.ts", "main::parse", 1, lex_score=9.0, distance=0.1),)
    query = "Parsing works locally but fails in CI. Which formats can I use?"
    assert await _tour(packages, query=query, bodies="preview") == ["src/parse.ts"]
    assert packages.manifest_reads == 0
    assert await _tour(packages, query="Which formats can I use?", bodies="preview") == [
        "src/parse.ts"
    ]
    assert packages.manifest_reads == 1


async def test_preview_can_keep_a_matching_test_for_the_second_behavior(
    packages: _Packages,
) -> None:
    packages.rows = (
        chunk_row(
            "t", "src/route_test.go", "app::TestDuplicateRoute", 1, lex_score=9.0, distance=0.1
        ),
        chunk_row("a", "src/dispatch.go", "app::Dispatch", 1, lex_score=8.0, distance=0.2),
        chunk_row("b", "src/table.go", "app::Insert", 1, lex_score=7.0, distance=0.3),
        chunk_row("c", "src/extra.go", "app::Initialize", 1, lex_score=6.0, distance=0.4),
    )
    query = "When do two registrations conflict? How does the first one survive?"
    assert (await _tour(packages, query=query, bodies="preview", top_k=3))[0] == "src/route_test.go"
    assert (await _tour(packages, query=query, top_k=3))[0] == "src/dispatch.go"


async def test_preview_keeps_a_better_match_ahead_of_a_common_word(packages: _Packages) -> None:
    packages.rows = (
        chunk_row("a", "src/build.py", "app::evolve", 1, lex_score=9.0, distance=0.1),
        chunk_row("b", "src/model.py", "app::member", 1, lex_score=8.0, distance=0.2),
    )
    query = "What does a record copy keep? What happens to a member that the caller omits?"
    assert (await _tour(packages, query=query, bodies="preview"))[0] == "src/build.py"
    assert (await _tour(packages, query=query))[0] == "src/model.py"


@pytest.mark.parametrize("path", ["src/route_test.go", "src/test_route.py", "src/route.spec.ts"])
def test_only_a_test_found_by_both_legs_keeps_its_preview_score(path: str) -> None:
    query = "How are duplicate registrations handled?"
    for via in ("both", "lexical", "vector"):
        unit = CodeUnit(path=path, score=1.0, via=via)
        ranked = _apply_fusion_signals([unit, _u("src/other.ts", 0.9)], query, file_preview=True)
        assert (ranked[0].path == path) == (via == "both")


def test_preview_counts_the_other_matches_in_a_supported_test_file() -> None:
    first = CodeUnit(path="src/jobs_test.go", score=1.0, via="both")
    second = CodeUnit(path=first.path, score=0.7, via="lexical")
    rival = _u("src/util.go", 1.05)
    query = "How are duplicate registrations handled?"
    for group in ([first, second], [second, first]):
        ranked = _apply_fusion_signals([rival, *group], query, file_preview=True)
        assert ranked[0].path == first.path
    # A match in one file cannot lift the other tests beside it.
    second = second.model_copy(update={"path": "src/other_test.go"})
    ranked = _apply_fusion_signals([rival, first, second], query, file_preview=True)
    assert ranked[0].path == rival.path


@pytest.mark.parametrize(
    "path",
    [
        "src/tests/route_test.go",
        "src/__tests__/route.spec.ts",
        "src/__mocks__/route.spec.ts",
        "src/e2e/route.spec.ts",
        "cypress/e2e/route.bench.ts",
        "cypress/route.stories.ts",
        "src/specs/route.spec.ts",
        "src/unit-tests/route_test.go",
        "src/bench/route_test.go",
        "src/route.bench.ts",
        "src/route.stories.ts",
        "docs/route.ts",
        ".github/workflows/run.yml",
        "package-lock.json",
    ],
)
def test_a_preview_still_demotes_auxiliary_paths(path: str) -> None:
    unit = CodeUnit(path=path, score=1.0, via="both")
    ranked = _apply_fusion_signals(
        [unit, _u("src/other.ts", 0.9)], "how is a duplicate rejected", file_preview=True
    )
    assert ranked[0].path == "src/other.ts"


async def test_a_tour_preview_keeps_the_manifest_lead(packages: _Packages) -> None:
    assert (await _tour(packages, bodies="preview"))[0] == "src/first.ts"
    unit = CodeUnit(path="src/route_test.go", score=1.0, via="both")
    ranked = _apply_fusion_signals(
        [unit, _u("src/other.ts", 0.9)], "where does this repo start?", file_preview=True
    )
    assert ranked[0].path == "src/other.ts"


async def test_entry_lead_uses_the_selected_model_and_batches_manifests(
    packages: _Packages,
) -> None:
    assert (await _tour(packages))[0] == "src/first.ts"
    assert "src/first.ts" not in await _tour(packages, exclude_unit_ids=["entry"])
    assert packages.manifest_reads == 1
    assert (await _tour(packages, model="other"))[0] == "src/a.py"
    packages.head = "second"
    assert (await _tour(packages))[0] == "src/second.ts"
    packages.failed = True
    degradations.begin()
    assert (await _tour(packages))[0] == "src/a.py"
    assert "code_index: entry_prior_dropped (RuntimeError)" in degradations.current()


@pytest.mark.parametrize(
    ("left_ms", "cut"),
    [(100, "package entries cut at the deadline"), (20, "package entries skipped")],
)
async def test_entries_the_deadline_cuts_are_named_as_a_cut(
    packages: _Packages, monkeypatch: pytest.MonkeyPatch, left_ms: int, cut: str
) -> None:
    async def stalled(*_a: Any) -> str:
        await asyncio.sleep(30)
        return ""

    monkeypatch.setattr(packages, "get_state", stalled)
    budget = deadline.Budget(ms=left_ms)
    st = SimpleNamespace(result=SimpleNamespace(partial=False, budget=budget), model="twin")
    degradations.begin()
    prior = await entries.entry_prior(
        cast(Any, packages), "acme", "code-entry", cast(Any, st), "where does this repo start?", []
    )
    assert prior == entries.EntryPrior()
    assert st.entries_cut == cut
    assert budget.cut == []  # the search names it once it has ranked
    assert degradations.current() == []


async def test_a_store_timeout_within_the_deadline_is_a_failed_read(
    packages: _Packages, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packages, "get_state", AsyncMock(side_effect=TimeoutError("store")))
    budget = deadline.Budget(ms=60_000)
    st = SimpleNamespace(
        result=SimpleNamespace(partial=False, budget=budget), model="twin", entries_cut=""
    )
    degradations.begin()
    await entries.entry_prior(
        cast(Any, packages), "acme", "code-entry", cast(Any, st), "where does this repo start?", []
    )
    assert st.entries_cut == ""
    assert degradations.current() == ["code_index: entry_prior_dropped (TimeoutError)"]


@pytest.mark.parametrize(
    "query",
    ["When does the timer in this project start?", "Which services does this project start?"],
)
async def test_a_question_about_a_specific_start_keeps_the_search_order(
    packages: _Packages, query: str
) -> None:
    assert (await _tour(packages, query=query))[0] == "src/a.py"


async def test_prefix_and_disabled_fusion_skip_manifests(
    packages: _Packages, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await _tour(packages, path_prefix="src/a"))[0] == "src/a.py"
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    assert (await _tour(packages))[0] == "src/a.py"
    assert packages.manifest_reads == 0


def test_constrained_search_keeps_auxiliary_order() -> None:
    for path in ("src/example.spec.ts", "docs/extension.ts", ".github/workflows/build.yml"):
        ranked = [_u(path, 1.0), _u("src/main.ts", 0.95)]
        assert (
            _apply_fusion_signals(ranked, "where does this repo start?", prose=False)[0].path
            == path
        )
