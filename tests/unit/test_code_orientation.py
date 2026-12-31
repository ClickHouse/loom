"""An index can orient a reader before any summaries or weekly stats exist."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.context import _build_map_text
from server.code.domain.extract.treesitter import file_symbol_id
from server.core.ttl_cache import TtlCache
from tests.unit.test_code_map import _Repo


class _Project(_Repo):
    def __init__(self) -> None:
        super().__init__([])
        self.reads = 0
        self.entry = "packages/core/src/index.ts"
        self.impl = "packages/core/src/channel.ts"
        self.other = "packages/core/src/sink.ts"
        self.test = "packages/core/tests/channel.spec.ts"

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {"git_head": {"value": self.head}}

    async def list_files(self, org: str, ns: str, **kw: Any) -> tuple[list[dict[str, Any]], int]:
        self.reads += 1
        return [{"path": self.entry}], 1

    async def live_paths_named(self, *args: Any, **kw: Any) -> list[str]:
        return []

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths) & {self.entry, self.impl, self.other, self.test}

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        live = await self.live_paths_present(org, ns, paths)
        return {p: {"chunk_count": 2, "index_error": ""} for p in live}

    async def chunks_for_paths(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw.get("source_only")
        return [
            dict(
                path=self.impl,
                kind="function",
                start_line=22,
                end_line=22,
                content="/** Copy the item. */\nreturn this.sink.write(item);",
            )
        ]

    async def caller_counts(self, *args: Any) -> dict[str, Any]:
        return {}

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        assert (org, ns) == ("o", "code-chan")
        self.reads += 1
        assert len(ids) <= 500
        if kw["edge_kinds"] == ["calls"]:
            return [
                {
                    "path": self.impl,
                    "tier": "treesitter",
                    "line": 22,
                    "from_symbol_id": "send",
                    "to_symbol_id": "write",
                    "to_qualified_name": "sink::write",
                    "confidence": 1.0,
                }
            ]
        if kw["direction"] == "callers":
            return [{"path": self.test, "to_qualified_name": self.impl, "tier": "treesitter"}]
        links = [
            (self.entry, self.impl),
            (self.impl, self.other),
            (self.impl, "removed.ts"),
            (self.other, self.impl),
        ]
        return [
            {"path": p, "to_qualified_name": target, "confidence": 1.0, "tier": "treesitter"}
            for p, target in links
            if file_symbol_id(p) in ids
        ]

    async def outline_rows_for_paths(
        self, org: str, ns: str, paths: list[str], **kw: Any
    ) -> tuple[dict[str, Any], str]:
        return {
            path: [
                dict(
                    symbol_id=name,
                    path=path,
                    kind="function",
                    name=name,
                    qualified_name="x::" + name,
                    start_line=start,
                    end_line=start + 12,
                    tier="treesitter",
                )
            ]
            for path, name, start in [(self.impl, "send", 17), (self.other, "write", 8)]
            if path in paths
        }, ""


@pytest.mark.usefixtures("_graph_only")
async def test_cold_map_connects_entry_to_implementation_and_test() -> None:
    project = _Project()
    text = await _build_map_text(project, "o", "code-chan", "", 0)  # type: ignore[arg-type]
    assert project.entry in text
    assert project.impl in text and "send" in text and "22" in text
    assert project.other in text and "write" in text
    assert "22 return this.sink.write(item);" in text
    assert project.test in text
    assert "removed.ts" not in text
    assert project.reads < 10


@pytest.fixture
def _graph_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from server.code.app import fan_in
    from server.embedding import embedder

    async def no_stats(*args: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(fan_in, "top_under", no_stats)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="test"))


@pytest.mark.usefixtures("_graph_only")
async def test_scoped_map_does_not_expand_repository_roots() -> None:
    project = _Project()
    text = await _build_map_text(project, "o", "code-chan", "lib/", 0)  # type: ignore[arg-type]
    assert project.entry not in text and project.reads == 0


def test_published_entries_outrank_wrappers_and_ignore_generated_code() -> None:
    from server.code.domain import orientation as tour

    named = ("lib/send.ts", "lib/send.d.ts", "dist/send.js", "tests/entry.ts")
    files = [{"path": "src/index.ts"}, {"path": "src/main.ts"}]
    assert tour.roots(named, files, [], repository="") == [
        "lib/send.ts",
        "src/index.ts",
        "src/main.ts",
    ]


def test_excerpts_skip_skeletons_and_conflicting_lines() -> None:
    from server.code.domain import orientation as tour

    base = {"path": "send.ts", "start_line": 7, "end_line": 8}
    chunks = [
        dict(base, kind="class_skeleton", content="invented\ninvented"),
        dict(base, kind="function", content="// lead\nold()\nwrite()\n"),
        dict(base, kind="function", content="new()\nwrite()\n"),
    ]
    assert tour.source_lines(chunks)["send.ts"] == {7: "", 8: "write()"}


def test_name_match_is_distinct_from_test_import() -> None:
    from server.code.domain import orientation as tour

    paths = ["src/queue.ts", "src/flush.ts"]
    linked = [dict(path="tests/channel.spec.ts", to_qualified_name=paths[0])]
    tests = tour.examples(
        linked,
        [
            {"path": p}
            for p in (
                "test-d/flush.spec.ts",
                "tests/flush.spec.ts",
                "tests/fixtures/queue.test.ts",
                "tests/queue.test-d.ts",
                "tests/unrelated.spec.ts",
            )
        ],
        paths,
        {},
    )
    assert {t["path"]: t["relation"] for t in tests} == {
        "tests/flush.spec.ts": "name matches",
        "tests/channel.spec.ts": "imports",
    }


@pytest.mark.usefixtures("_graph_only")
async def test_existing_summary_keeps_its_budget_and_skips_tour() -> None:
    project = _Project()
    project.summaries = [{"scope_path": "src/queue", "summary": "Queue implementation"}]
    text = await _build_map_text(project, "o", "code-chan", "", 250)  # type: ignore[arg-type]
    assert "src/queue" in text and not project.reads


@pytest.mark.usefixtures("_graph_only")
async def test_small_map_budget_bounds_the_new_section() -> None:
    from server.code.app.index.packs import estimate_tokens

    project = _Project()
    text = await _build_map_text(project, "o", "code-chan", "", 72)  # type: ignore[arg-type]
    assert estimate_tokens(text) <= 72


def test_names_choose_the_nearest_package_and_explicit_imports_can_cross_roots() -> None:
    from server.code.domain import orientation as tour

    impl = "packages/lib/src/current/runtime/send.ts"
    current = "packages/lib/src/current/runtime/tests/send.test.ts"
    old = "packages/lib/src/old/tests/send.test.ts"
    remote = "integration/tests/channel.spec.ts"
    matches = tour.examples(
        [{"path": remote, "to_qualified_name": impl}],
        [{"path": old}, {"path": current}],
        [impl],
        {},
    )
    assert {t["path"] for t in matches} == {current, remote}


def test_import_walk_shares_slots_and_ranks_implementation_ahead_of_small_siblings() -> None:
    from server.code.domain import orientation as tour

    def edge(owner: str, target: str, confidence: float = 1.0) -> dict[str, Any]:
        return {"path": owner, "to_qualified_name": target, "confidence": confidence}

    rows = [
        edge("index.ts", "aliases.ts"),
        edge("index.ts", "runtime.ts"),
        edge("index.ts", "stale.ts"),
        edge("index.ts", "broken.ts"),
        edge("main.ts", "start.ts"),
        edge("api.ts", "indirect.ts", 0.8),
    ]
    files = {
        path: {"chunk_count": size, "index_error": "parse failed" if path == "broken.ts" else ""}
        for path, size in (
            ("aliases.ts", 1),
            ("runtime.ts", 8),
            ("broken.ts", 22),
            ("start.ts", 1),
            ("indirect.ts", 100),
        )
    }
    assert tour.neighbors(rows, set(), files, limit=2) == ["runtime.ts", "start.ts"]
    assert tour.neighbors(rows[::-1], set(), files, limit=3) == [
        "runtime.ts",
        "start.ts",
        "aliases.ts",
    ]


def test_imports_from_test_support_files_are_not_test_cases() -> None:
    from server.code.domain import orientation as tour

    candidates = [
        {"path": path, "to_qualified_name": "src/main.ts"}
        for path in ["test/manual/run.ts", "test/index.ts", "test/test_start.ts"]
    ]
    tests = tour.examples(candidates, [], ["src/main.ts"], {})
    assert [t["path"] for t in tests] == ["test/test_start.ts"]


def test_tour_follows_delegation_past_repeated_checks_and_stops_at_cycles() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    def symbol(name: str, path: str, line: int) -> dict[str, Any]:
        return dict(
            name=name,
            symbol_id=name,
            qualified_name="lib::" + name,
            path=path,
            start_line=line,
            end_line=line + 9,
        )

    entry = "src/index.ts"
    impl = "src/service.ts"
    symbols = [
        symbol("submit", entry, 1),
        symbol("check", entry, 20),
        symbol("send", impl, 3),
        symbol("write", impl, 18),
    ]
    targets = {s["name"]: s for s in symbols}

    def call(owner: str, line: int, target: str) -> dict[str, Any]:
        return dict(
            from_symbol_id=owner,
            path=targets[owner]["path"],
            to_symbol_id=target,
            line=line,
            confidence=1.0,
        )

    sites = [
        call("submit", 2, "check"),
        call("submit", 3, "check"),
        call("submit", 5, "send"),
        call("send", 8, "write"),
        call("write", 19, "submit"),
        call("send", 7, "send"),
        call("submit", 1, "absent"),
        call("submit", 15, "write"),
        dict(call("submit", 4, "write"), path="other.ts"),
    ]
    source = {entry: {5: "return service.send(input);"}, impl: {8: "await write(input);"}}

    def render(rows: list[dict[str, Any]]) -> list[str]:
        return tour.render(
            [entry], (), [entry, impl], [], symbols, rows, targets, [], source, Counter()
        )

    lines = render(sites)
    assert lines == render(sites[::-1])
    start = next(line for line in lines if "submit:1-10" in line)
    assert "5→send" in start and "src/service.ts:3" in start and "8→write" in start
    assert "→submit" not in start and start.count("→send") == 1
    assert "15→" not in start and "4→" not in start
    assert start.count("→check") <= 1


def test_tour_preserves_whitespace_in_paths_and_source_literals() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "two  spaces/main.ts"
    text = 'return join("a  b");'
    lines = tour.render([path], (), [path], [], [], [], {}, [], {path: {3: text}}, Counter())
    assert any(path in line for line in lines)
    assert any(text in line for line in lines)


def test_test_example_prefers_the_matching_import_in_either_order() -> None:
    from server.code.domain import orientation as tour

    implementation = "src/transform.ts"
    paths = [implementation, "src/logging.ts", "packages/other/src/transform.ts"]
    links = [dict(path="tests/transform.spec.ts", to_qualified_name=p) for p in paths]
    for order in (links, links[::-1]):
        (example,) = tour.examples(order, [], paths, {})
        assert example["to_qualified_name"] == implementation
        assert example["relation"] == "imports"


def test_unresolved_receiver_keeps_the_source_line_without_a_recursive_claim() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/worker.ts"
    worker = dict(
        path=path,
        name="start",
        symbol_id="worker",
        qualified_name="src::Worker::start",
        start_line=1,
        end_line=40,
    )
    site = dict(path=path, line=33, from_symbol_id="worker", to_symbol_id="worker")
    source = {i: f"await step{i}();" for i in range(2, 31)}
    source[33] = "return factory.create(Service).start();"
    lines = tour.render(
        [path], (), [path], [], [worker], [site], {"worker": worker}, [], {path: source}, Counter()
    )
    assert any(source[33] in line for line in lines)
    assert all("→Worker::start" not in line for line in lines)


def test_benchmark_directories_are_outside_the_runtime_tour() -> None:
    from server.code.domain import orientation as tour

    for dirname in ("bench", "benchmark", "benchmarks"):
        assert not tour.source(f"src/{dirname}/main.ts")
        links = [dict(path=f"test/{dirname}/write.test.ts", to_qualified_name="src/write.ts")]
        assert not tour.examples(links, [], ["src/write.ts"], {})


def test_a_call_path_keeps_the_factory_that_supplies_the_receiver() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/index.ts"
    symbols: list[dict[str, Any]] = [
        dict(
            path=path,
            name=name,
            symbol_id=name,
            qualified_name="src::" + name,
            start_line=start,
            end_line=start + 6,
        )
        for name, start in (("run", 1), ("makeWriter", 10), ("send", 20), ("flush", 30))
    ]
    sites = [
        dict(path=path, line=n, from_symbol_id=caller, to_symbol_id=dest)
        for caller, dest, n in (("run", "makeWriter", 2), ("run", "send", 3), ("send", "flush", 22))
    ]
    source = {2: "const writer = makeWriter();", 3: "return writer.send();", 22: "return flush();"}
    lines = tour.render(
        [path],
        (),
        [path],
        [],
        symbols,
        sites,
        {s["symbol_id"]: s for s in symbols},
        [],
        {path: source},
        Counter(),
    )
    start = next(line for line in lines if "run:1-7" in line)
    assert "2→makeWriter" in start and "3→send" in start and "22→flush" in start


@pytest.mark.usefixtures("_graph_only")
async def test_limited_pack_reserves_space_for_revision_and_call_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_context import CodeContextPackInput
    from server.code.app import context
    from server.settings import settings

    project = _Project()
    project.head = "c" * 40
    read = project.chunks_for_paths

    async def with_exports(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        rows = await read(*args, **kw)
        body = "\n".join(
            f"export {{ send{i} }} from './large-public-module-{i}';" for i in range(1, 14)
        )
        rows.append(dict(path=project.entry, kind="file", start_line=1, end_line=13, content=body))
        return rows

    async def no_docs(org: str, ns: str, text: str, budget: int) -> str:
        return text

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(project, "chunks_for_paths", with_exports)
    monkeypatch.setattr(context, "CodeRepo", lambda: project)
    monkeypatch.setattr(context, "_with_repo_docs", no_docs)
    monkeypatch.setattr(context, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(context, "_MAP_CACHE", TtlCache(900, name="code.map", maxsize=10))
    answer = await context.handle_code_context_pack(
        CodeContextPackInput(org="o", namespace="code-chan", token_budget=180)
    )
    assert answer.tokens_used <= 180
    assert answer.context.startswith(f"Indexed commit {project.head}\n")
    assert answer.context.count("context truncated") == 1
    assert "22→write" in answer.context and project.impl in answer.context


def test_import_walk_keeps_shared_implementations_among_many_small_importers() -> None:
    from server.code.domain import orientation as tour

    edges: list[dict[str, Any]] = [
        dict(path=f"src/{parent}.ts", to_qualified_name=f"src/{target}.ts", confidence=1.0)
        for parent, target in (
            ("a", "options"),
            ("a", "store"),
            ("b", "store"),
            ("b", "options"),
            ("c", "tag"),
            ("d", "flags"),
            ("e", "defaults"),
        )
    ]
    files = {edge["to_qualified_name"]: {"chunk_count": 1, "index_error": ""} for edge in edges}
    files["src/store.ts"]["chunk_count"] = 40
    for order in (edges, list(reversed(edges))):
        selected = tour.neighbors(order, set(), files, limit=3)
        assert "src/store.ts" in selected
        assert "src/options.ts" in selected


def test_named_test_beats_unrelated_tests_importing_the_same_barrel() -> None:
    from server.code.domain import orientation as tour

    paths = ["src/index.ts", "src/connection/RequestQueue.ts"]
    links = [
        dict(path=f"tests/functional/{name}.test.ts", to_qualified_name=paths[0])
        for name in ["alpha", "batch", "request-queue"]
    ]
    first = tour.examples(links, [], paths, {})[0]
    assert first == dict(path=links[-1]["path"], relation="imports", to_qualified_name=paths[0])


def test_tour_keeps_modules_behind_an_entry_factory() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    root, factory, work = "src/index.ts", "src/factory.ts", "src/impl/run.ts"
    stubs = [f"src/types{i}.ts" for i in range(14)]
    paths = [root, factory, *stubs, work]
    imports = [dict(path=root, to_qualified_name=p, confidence=1.0) for p in paths[1:-1]]
    imports.append(dict(path=factory, to_qualified_name=work, confidence=1.0))
    symbols: list[dict[str, Any]] = [
        dict(name=name, path=p, symbol_id=name, qualified_name=name, start_line=1, end_line=16)
        for name, p in (("make", factory), ("execute", work))
    ]
    sites = [dict(path=factory, from_symbol_id="make", to_symbol_id="execute", line=2)]
    lines = tour.render(
        [root],
        (),
        paths,
        imports,
        symbols,
        sites,
        {s["name"]: s for s in symbols},
        [],
        {factory: {2: "return execute()"}},
        Counter(),
    )
    assert any("execute:1-16" in line for line in lines)


def test_factory_locals_include_called_callbacks_and_ignore_unrelated_assignments() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    source = {i: f"other.fn{i} = build{i}()" for i in range(1, 10)}
    source.update(
        {
            11: "const dispatch: Dispatch = (event) => {",
            12: "return apply(event)",
            13: "}",
            14: "const send = () => dispatch(current)",
            15: "return { send }",
        }
    )
    snippets = tour._snippets(source, Counter(), 4)
    assert "11 " + source[11] in snippets
    assert "14 " + source[14] in snippets


def test_large_factory_lists_bindings_inside_its_span_without_inventing_edges() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/start.ts"
    factory = dict(
        path=path, name="start", symbol_id="s", qualified_name="start", start_line=3, end_line=61
    )
    source = {n: f"const run{n} = () => send({n})" for n in range(10, 21)}
    source[1] = "const outside = () => ignore()"
    source[50] = "const dispatch: Dispatch = ("
    lines = tour.render(
        [path], (), [path], [], [factory], [], {"s": factory}, [], {path: source}, Counter()
    )
    bindings = next(line for line in lines if "Local bindings" in line)
    assert "run10:10" in bindings and "dispatch:50" in bindings
    assert "outside" not in bindings and "→" not in bindings


def test_a_tested_method_keeps_its_place_when_call_targets_are_known() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    root, impl = "src/main.ts", "src/worker.ts"
    rows: list[dict[str, Any]] = [
        dict(
            name=name, symbol_id=name, path=path, qualified_name=name, start_line=n, end_line=n + 4
        )
        for n, (name, path) in enumerate(
            [(f"wrapper{i}", root) for i in range(5)]
            + [("save", impl)]
            + [(f"inner{i}", impl) for i in range(5)],
            1,
        )
    ]
    sites = [
        dict(path=root, from_symbol_id=f"wrapper{i}", to_symbol_id=f"inner{i}", line=i + 1)
        for i in range(5)
    ]
    lines = tour.render(
        [root],
        (),
        [root, impl],
        [],
        rows,
        sites,
        {r["name"]: r for r in rows},
        [],
        {},
        Counter(save=5, inner0=1, inner1=1, inner2=1, inner3=1, inner4=1),
    )
    assert any("save:6-10" in line for line in lines)


def test_tour_keeps_awaited_siblings_in_source_order_across_a_deeper_branch() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/start.ts"
    rows: list[dict[str, Any]] = [
        dict(
            path=path,
            name=name,
            symbol_id=name,
            qualified_name=name,
            start_line=10 * n,
            end_line=10 * n + 9,
        )
        for n, name in enumerate(("run", "open", "prepare", "sync", "apply"), 1)
    ]
    source = {12: "await open()", 13: "await prepare()", 16: "await sync()", 42: "apply()"}
    sites = [
        dict(path=path, from_symbol_id=caller, to_symbol_id=callee, line=line)
        for caller, callee, line in (
            ("run", "open", 12),
            ("run", "prepare", 13),
            ("run", "sync", 16),
            ("sync", "apply", 42),
        )
    ]
    lines = tour.render(
        [path],
        (),
        [path],
        [],
        rows,
        sites[::-1],
        {r["name"]: r for r in rows},
        [],
        {path: source},
        Counter(),
    )
    run = next(line for line in lines if "run:10-19" in line)
    assert run.index("12→open") < run.index("13→prepare") < run.index("16→sync")
    assert "then `42→apply" in run
    assert run.count("then ") == 1


def test_tour_keeps_a_busy_function_below_the_per_file_cutoff() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/query.ts"
    rows = [
        dict(
            path=path,
            name=name,
            symbol_id=name,
            qualified_name=name,
            kind="function",
            start_line=n * 10,
            end_line=n * 10 + 9,
        )
        for n, name in enumerate(
            [*(f"option{i}" for i in range(12)), "execute", "send", "read", "close"], 1
        )
    ]
    usage = Counter(option0=4)
    symbols = tour.definitions({path: rows}, [path], {}, usage)
    sites = [
        dict(path=path, from_symbol_id="execute", to_symbol_id=name, line=n)
        for n, name in enumerate(("send", "read", "close"), 131)
    ]
    lines = tour.render(
        [path], (), [path], [], symbols, sites, {s["name"]: s for s in symbols}, [], {}, usage
    )
    assert any("execute:130-139" in line and "→send" in line for line in lines)
    assert any("option0:10-19" in line for line in lines)
    assert sum(line.startswith("  * ") for line in lines) == 5


def test_factory_method_does_not_link_to_a_local_function_by_name_alone() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    path = "src/app.ts"
    wrapper = dict(
        path=path, name="run", symbol_id="run", qualified_name="app::run", start_line=1, end_line=40
    )
    start = dict(
        path=path,
        name="start",
        symbol_id="start",
        qualified_name="app::start",
        start_line=42,
        end_line=50,
    )
    rows: list[dict[str, Any]] = [wrapper, start]
    site = dict(from_symbol_id="run", to_symbol_id="start", path=path, line=35)
    source = {n: f"await prepare{n}()" for n in range(2, 30)}
    source[35] = "const job = makeWorker().start()"
    targets = {s["symbol_id"]: s for s in rows}

    def render(tier: str) -> str:
        return "\n".join(
            tour.render(
                [path],
                (),
                [path],
                [],
                rows,
                [dict(site, tier=tier)],
                targets,
                [],
                {path: source},
                Counter(),
            )
        )

    text = render("treesitter")
    assert "35→start" not in text
    assert source[35] in text
    assert "35→start" in render("scip")
    source[35] = "const job = makeWorker().start(start())"
    assert "35→start" in render("treesitter")


async def test_tour_follows_external_implementations_once_in_edge_order() -> None:
    from server.code.app.orientation import _call_sites

    class Graph:
        def __init__(self) -> None:
            self.reads: list[list[str]] = []

        async def edges_for_symbols(
            self, org: str, ns: str, ids: list[str], **kw: Any
        ) -> list[dict[str, Any]]:
            assert (org, ns) == ("o", "code-test")
            self.reads.append(ids)
            assert kw["min_confidence"] == 0.8
            assert kw["limit"] == (2048 if len(self.reads) == 1 else 2044)
            names = ["writer", "stub", "test", "queue"] if ids == ["entry"] else ["sink"]
            return [
                dict(from_symbol_id=ids[0], to_symbol_id="future", tier="scip"),
                *(dict(from_symbol_id=ids[0], to_symbol_id=n, tier="treesitter") for n in names),
            ]

        async def symbol_spans_by_ids(
            self, org: str, ns: str, ids: list[str], *, source_only: bool
        ) -> list[dict[str, Any]]:
            assert source_only and "future" not in ids
            assert (org, ns) == ("o", "code-test")
            return [
                dict(
                    symbol_id=n,
                    path="tests/run.test.ts" if n == "test" else f"src/{n}.ts",
                    start_line=1,
                    end_line=1 if n == "stub" else 10,
                )
                for n in reversed(ids)
            ]

    repo = Graph()
    targets: dict[str, dict[str, Any]] = {"entry": {}}
    sites = await _call_sites(repo, "o", "code-test", targets)  # type: ignore[arg-type]
    assert repo.reads == [["entry"], ["writer", "queue"]]
    assert "test" not in targets
    assert "stub" in targets and "sink" in targets
    assert len(sites) == 5


def test_full_tour_leads_with_the_public_chain_without_repeating_it() -> None:
    from collections import Counter

    from server.code.domain import orientation as tour

    paths = ["src/index.ts", "src/store.ts", "src/log.ts"]
    rows: list[dict[str, Any]] = [
        dict(path=path, symbol_id=name, qualified_name=name, name=name, start_line=1, end_line=6)
        for path, name in zip(paths, ["save", "insert", "record"], strict=True)
    ]
    sites = [
        dict(path=row["path"], line=2, from_symbol_id=row["name"], to_symbol_id=dst)
        for row, dst in zip(rows[:2], ["insert", "record"], strict=True)
    ]
    lines = tour.render(
        paths[:1],
        (),
        paths,
        [],
        rows,
        sites,
        {s["name"]: s for s in rows},
        [],
        {paths[0]: {1: "export function save() {", 2: "return insert()"}},
        Counter(),
    )
    lead = lines[lines.index("### Main paths") + 1]
    assert "save:1-6" in lead and "2→insert" in lead and "2→record" in lead
    assert sum("save:1-6" in line for line in lines) == 1


@pytest.mark.usefixtures("_graph_only")
@pytest.mark.parametrize("starts", [1, 2])
async def test_unpublished_files_do_not_enter_the_map_cache(starts: int) -> None:
    from server.code.app.context import _MAP_CACHE, _render_map
    from server.observability import degradations

    class Publishing(_Project):
        checks = 0
        paused = True

        async def all_state(self, org: str, ns: str) -> dict[str, Any]:
            self.checks += 1
            state = await super().all_state(org, ns)
            if self.paused and self.checks >= starts:
                state["commit_slice"] = {"value": self.head + "..next:1"}
            return state

    repo = Publishing()
    _MAP_CACHE.clear()
    try:
        with degradations.scoped():
            busy = await _render_map(repo, "o", "code-chan", "", 0)  # type: ignore[arg-type]
            assert repo.impl not in busy.text
            assert any("tour_index_updating" in note for note in degradations.current())
        repo.paused = False
        ready = await _render_map(repo, "o", "code-chan", "", 0)  # type: ignore[arg-type]
        assert repo.impl in ready.text
    finally:
        _MAP_CACHE.clear()


def test_call_scans_skip_oversize_lines() -> None:
    from server.code.domain import orientation

    path = "test/lib.spec.ts"
    excerpt = {
        path: {
            1: "testFoo()",
            2: "x" * 200 + "()",
            3: "x" * 140 + ".testBar()",
            4: "x" * 142 + ".hidden()",
        }
    }
    assert orientation.test_calls([{"path": path}], excerpt) == {"testFoo": 1, "testBar": 1}


async def test_examples_check_all_candidates_within_the_store_limit() -> None:
    from server.code.app.orientation import _examples

    class Imports(_Project):
        async def edges_for_symbols(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
            return [
                {"path": path, "tier": "treesitter", "to_qualified_name": self.impl}
                for path in [*(f"tests/{n}.spec.ts" for n in range(500)), self.test]
            ]

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            assert len(paths) <= 500
            return {self.test}.intersection(paths)

    repo = Imports()
    found = await _examples(repo, "o", "code-chan", [repo.impl], {})  # type: ignore[arg-type]
    assert [item["path"] for item in found] == [repo.test]


@pytest.mark.usefixtures("_graph_only")
@pytest.mark.parametrize("state", [{}, {"git_head": {"value": ""}}])
async def test_first_backfill_waits_for_a_published_head(state: dict[str, Any]) -> None:
    from server.code.app.context import _MAP_CACHE, _render_map
    from server.observability import degradations

    state = state.copy()

    class FirstPass(_Project):
        async def all_state(self, org: str, ns: str) -> dict[str, Any]:
            return state

    repo = FirstPass()
    repo.head = ""
    _MAP_CACHE.clear()
    try:
        with degradations.scoped():
            result = await _render_map(repo, "o", "code-chan", "", 0)  # type: ignore[arg-type]
            assert repo.impl not in result.text
            assert repo.reads == 0
            assert any("tour_index_updating" in note for note in degradations.current())
        state["backfill_cursor:index"] = {"value": "10"}
        with degradations.scoped():
            await _render_map(repo, "o", "code-chan", "", 0)  # type: ignore[arg-type]
            assert any("tour_index_updating" in note for note in degradations.current())
    finally:
        _MAP_CACHE.clear()


class _CountedProject(_Project):
    """A ranked entry with a test importing it and no card text."""

    def __init__(self) -> None:
        super().__init__()
        self.entry = "src/index.ts"
        self.test = "tests/channel.spec.ts"
        self.summaries = [
            dict(scope_path=p, summary=" ", pagerank=0.1, in_degree=i)
            for i, p in enumerate([self.entry, *(f"src/file{i}.ts" for i in range(59))])
        ]
        self.callers = [dict(path=f"src/lib{i}.ts", callers=i + 1) for i in range(20)]
        self.cards: dict[str, str] = {}
        self.target = self.entry
        self.tier = "treesitter"
        self.entry_source = "export const channel = createChannel();"
        self.test_source = [
            "it('sends', () => {",
            "  channel.send(item);",
            "  expect(log).toEqual([item]);",
        ]

    async def cards_for_paths(self, *args: Any, **kw: Any) -> dict[str, str]:
        return self.cards

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        self.reads += 1
        assert (org, ns) == ("o", "code-chan")
        assert ids == [file_symbol_id(self.entry)]
        assert kw["tests_only"] and kw["direction"] == "callers" and kw["min_confidence"] == 1.0
        return [dict(path=self.test, to_qualified_name=self.target, tier=self.tier)]

    async def chunks_for_paths(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw["source_only"]
        return [
            dict(path=self.entry, kind="file", start_line=7, end_line=7, content=self.entry_source),
            dict(
                path=self.test,
                kind="file",
                start_line=1,
                end_line=22,
                content="\n".join(
                    [
                        "import {channel} from '../src/index';",
                        *([""] * 17),
                        "describe('channel', () => {",
                        *self.test_source,
                    ]
                ),
            ),
        ]

    async def render(self, budget: int = 0, prefix: str = "") -> str:
        return await _build_map_text(self, "o", "code-chan", prefix, budget)  # type: ignore[arg-type]


@pytest.mark.usefixtures("_graph_only")
@pytest.mark.parametrize("with_callers", [False, True])
async def test_blank_cards_make_room_for_source_without_losing_counts(
    monkeypatch: pytest.MonkeyPatch, with_callers: bool
) -> None:
    from server.code.app import fan_in
    from server.code.app.context import blend_map_entries
    from server.code.domain.units import reply_chars

    async def stats(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            dict(qualified_name="queue::send", fan_in_nontest=23, caller_files=6, path="queue.ts")
        ]

    monkeypatch.setattr(fan_in, "top_under", stats)
    project = _CountedProject()
    if not with_callers:
        project.callers.clear()
    original = "\n".join(blend_map_entries(project.summaries, project.callers, {}))
    text = await project.render()
    assert "7 export const channel = createChannel();" in text
    assert f"`{project.test}` (indexed import of `{project.entry}`)" in text
    assert "21 channel.send(item);" in text and "22 expect(log).toEqual([item]);" in text
    assert "## Runtime tour" not in text
    assert "queue::send` — 23 call sites in 6 files (queue.ts)" in text
    counts = text.split("\n", 1)[1].split("\n\n## Most-called symbols")[0]
    assert len(counts) <= len(original) and reply_chars(counts) <= reply_chars(original)
    assert all(f"`{r['scope_path']}` {r['in_degree']} include" in counts for r in project.summaries)
    if with_callers:
        assert all(f"`{r['path']}` {r['callers']} caller" in counts for r in project.callers)
        assert counts.index("`src/lib0.ts`") < counts.index("`src/file0.ts`")
    assert project.reads == 1


@pytest.mark.usefixtures("_graph_only")
@pytest.mark.parametrize(
    "case", ["summary", "caller", "prefix", "budget", "few", "other_language", "unranked"]
)
async def test_counted_maps_skip_unhelpful_source_reads(case: str) -> None:
    project = _CountedProject()
    if case == "summary":
        project.summaries[1]["summary"] = "File card."
    if case == "caller":
        project.cards = {"src/lib0.ts": "File card."}
    if case == "few":
        project.summaries = project.summaries[:2]
        project.callers.clear()
    if case == "other_language":
        project.summaries[0]["scope_path"] = "main.py"
    if case == "unranked":
        project.summaries[0]["pagerank"] = 0
    text = await project.render(100 if case == "budget" else 0, "src/" if case == "prefix" else "")
    assert "included by" in text and project.reads == 0
    if case in {"caller", "summary"}:
        assert "File card." in text


@pytest.mark.usefixtures("_graph_only")
async def test_document_pointers_cannot_force_ranked_files_out_of_the_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from server.code.app import context
    from server.code.app.index.packs import estimate_tokens
    from server.knowledge.app import repo_docs, source_publication
    from server.observability import degradations

    project = _CountedProject()
    project.head = "a" * 40
    project.callers.clear()
    docs = [
        repo_docs.RepoDoc(
            source_uri=f"README{i}.md", title="Overview", description="Explanation of channel"
        )
        for i in range(4)
    ]
    retain = Mock()
    monkeypatch.setattr(source_publication, "retain", retain)
    monkeypatch.setattr(
        repo_docs,
        "list_repo_docs",
        AsyncMock(return_value=repo_docs.RepoListing("repo-chan", docs)),
    )
    context._MAP_CACHE.clear()
    try:
        with degradations.scoped():
            full = f"Indexed commit {project.head}\n{await project.render()}"
            room = estimate_tokens(full) + 40
            text = await context._orientation_text(project, "o", "code-chan", room)  # type: ignore[arg-type]
            assert "Entry candidate" in full and text == full
            retain.assert_not_called()
            text = await context._orientation_text(project, "o", "code-chan", 0)  # type: ignore[arg-type]
            assert text.startswith(full) and "README3.md" in text
            retain.assert_called_once()
    finally:
        context._MAP_CACHE.clear()


@pytest.mark.parametrize(
    "tail",
    [
        {19: "/*", 22: "expect(log).toEqual([item]);", 23: "*/"},
        {22: "expect(log).toEqual([item]); });"},
        {22: "});", 23: "it('" + "x" * 160 + "', () => {", 24: "channel.drop(item);"},
        {24: "channel.drop(item);"},
        {22: "afterEach(() => cleanup());"},
        {22: "it.skip('other', () => {"},
        {22: "});", 23: "afterEach(() => cleanup());"},
        {20: "it('sends', () => {}); afterEach(() => {", 22: "expect(channel.open).toBe(false);"},
        {19: "describe.skip('disabled', () => {", 22: "expect(log).toEqual([item]);"},
        {19: "const sample = `", 22: "expect(log).toEqual([item]);", 23: "`;"},
        {18: "/*", 19: " * */ /*", 22: "expect(log).toEqual([item]);"},
        {19: "/*/", 22: "expect(log).toEqual([item]);", 23: "});", 24: "//*/"},
        {19: "// channel\u2028/*", 22: "expect(log).toEqual([item]);", 23: "*/"},
        {21: "channel.send(item); /*", 22: "expect(log).toEqual([item]);", 23: "*/"},
        {21: "const sample = `", 22: "expect(log).toEqual([item]);", 23: "`;"},
        {22: "expect(log).toEqual([item]);", 1: None},
    ],
)
def test_a_counted_example_never_stitches_statements_across_tests(
    tail: dict[int, str | None],
) -> None:
    from server.code.domain.orientation import entry_example

    test = {"to_qualified_name": "index.ts", "path": "channel.spec.ts"}
    lines = {
        **dict.fromkeys(range(1, 20), ""),
        20: "it('sends', () => {",
        21: "channel.send(item);",
        **tail,
    }
    source = {
        "index.ts": {7: "export const channel = createChannel();"},
        "channel.spec.ts": {n: s for n, s in lines.items() if s is not None},
    }
    assert entry_example(test, source) == []


@pytest.mark.usefixtures("_graph_only")
@pytest.mark.parametrize(
    "case",
    [
        "unlinked",
        "wrong_tier",
        "stale",
        "next_suite",
        "no_source",
        "oversize",
        "publishing",
        "error",
    ],
)
async def test_counted_maps_keep_every_original_line_on_a_missing_example(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from server.code.app.context import blend_map_entries
    from server.observability import degradations

    project = _CountedProject()
    if case == "unlinked":
        project.target = project.impl
    if case == "wrong_tier":
        project.tier = "scip"
    if case == "stale":
        from unittest.mock import AsyncMock

        monkeypatch.setattr(project, "live_paths_present", AsyncMock(return_value=set()))
    if case == "next_suite":
        project.test_source[2] = "describe('another suite', () => {"
    if case == "no_source":
        project.entry_source = "// no indexed statement"
    if case == "oversize":
        project.entry_source = "channel('" + "雪" * 120 + "');"
    if case == "publishing":

        async def publishing(*args: Any) -> dict[str, Any]:
            return {
                "git_head": {"value": project.head},
                "commit_slice": {"value": project.head + "..next:1"},
            }

        monkeypatch.setattr(project, "all_state", publishing)
    if case == "error":

        async def fail(*args: Any, **kw: Any) -> None:
            raise ConnectionError("source unavailable")

        monkeypatch.setattr(project, "chunks_for_paths", fail)
    with degradations.scoped():
        text = await project.render()
        assert text.splitlines()[1:] == blend_map_entries(project.summaries, project.callers, {})
        assert bool(degradations.current()) == (case in {"publishing", "error"})
    assert project.reads == (0 if case == "publishing" else 1)
