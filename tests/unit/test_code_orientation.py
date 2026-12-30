"""An index can orient a reader before any summaries or weekly stats exist."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.context import _build_map_text
from server.code.domain.extract.treesitter import file_symbol_id
from tests.unit.test_code_map import _Repo


class _Project(_Repo):
    def __init__(self) -> None:
        super().__init__([])
        self.reads = 0
        self.entry = "packages/core/src/index.ts"
        self.impl = "packages/core/src/channel.ts"
        self.other = "packages/core/src/sink.ts"
        self.test = "packages/core/tests/channel.spec.ts"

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
                    "line": 22,
                    "from_symbol_id": "send",
                    "to_symbol_id": "write",
                    "to_qualified_name": "sink::write",
                    "confidence": 1.0,
                }
            ]
        if kw["direction"] == "callers":
            return [{"path": self.test, "to_qualified_name": self.impl}]
        links = [
            (self.entry, self.impl),
            (self.impl, self.other),
            (self.impl, "removed.ts"),
            (self.other, self.impl),
        ]
        return [
            {"path": p, "to_qualified_name": target, "confidence": 1.0}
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
    symbols = [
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
    monkeypatch.setattr(context, "_MAP_CACHE", context.TtlCache(900, name="code.map", maxsize=10))
    answer = await context.handle_code_context_pack(
        CodeContextPackInput(org="o", namespace="code-chan", token_budget=180)
    )
    assert answer.tokens_used <= 180
    assert answer.context.startswith(f"Indexed commit {project.head}\n")
    assert answer.context.count("context truncated") == 1
    assert "22→write" in answer.context and project.impl in answer.context


def test_import_walk_keeps_shared_implementations_among_many_small_importers() -> None:
    from server.code.domain import orientation as tour

    edges = [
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
    symbols = [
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
    rows = [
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
