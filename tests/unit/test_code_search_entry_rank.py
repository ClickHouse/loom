"""Search demotes TypeScript tests and benchmarks, and a tour starts at package entries."""

from __future__ import annotations

import json

import pytest

from server.code.app.search.entries import _repo_name, lead_manifest_paths, lead_units
from server.code.app.search.priors import (
    _apply_fusion_signals,
    _noise_path,
    is_orientation_query,
)
from server.code.domain.index.package_entries import (
    entry_candidates,
    grouped_entry_candidates,
    ordered_lead_groups,
)
from server.code.domain.units import CodeUnit


def _u(path: str, score: float = 0.03, symbol: str = "") -> CodeUnit:
    return CodeUnit(path=path, score=score, symbol=symbol)


def test_typescript_tests_benchmarks_and_bench_files_are_noise() -> None:
    assert _noise_path("packages/zod/src/v4/classic/tests/grid.test.ts")
    assert _noise_path("src/__tests__/parse.spec.ts")
    assert _noise_path("src/__mocks__/fs.ts")
    assert _noise_path("bench/string.ts")
    assert _noise_path("packages/zod/src/v4/classic/parse.bench.ts")
    assert _noise_path("src/widget.stories.tsx")
    assert _noise_path("src/check.test-d.ts")
    assert not _noise_path("ci/workflows/pull_request.py")
    assert not _noise_path("src/index.ts")
    assert not _noise_path("docs/_ext/retry_directive.py")
    assert not _noise_path("src/benchmark.ts")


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


def test_a_named_symbol_outranks_a_close_adapter() -> None:
    parse = _u("packages/zod/src/v4/core/schemas.ts", 0.70, symbol="zod::ZodType::_parse")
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
    flat = entry_candidates(manifests)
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
    assert _repo_name("acme", "code-zod") == "zod"
    assert _repo_name("acme", "missing") == ""


def test_an_orientation_lead_puts_the_entry_ahead_of_a_higher_score() -> None:
    entry = _u("src/index.ts", 0.2)
    bench = _u("bench/string.ts", 0.9)
    out = lead_units(["src/index.ts"], [bench, entry])
    assert [unit.path for unit in out] == ["src/index.ts", "bench/string.ts"]
    assert out[0].score > out[1].score


def test_a_lead_injects_nothing_when_the_repository_names_no_entry() -> None:
    bench = _u("bench/string.ts", 0.9)
    assert lead_units([], [bench]) == [bench]
