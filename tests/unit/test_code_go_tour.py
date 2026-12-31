"""Module roots and indexed calls for Go repository tours."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.context import blend_map_entries
from server.code.domain import package_tour as package
from server.code.domain.extract.lang_go import parse_go
from server.code.domain.units import reply_chars
from tests.unit.test_code_orientation import _graph_only  # noqa: F401
from tests.unit.test_code_package_tour import _Package, _site, _span

pytestmark = pytest.mark.usefixtures("_graph_only")


class _Go(_Package):
    def __init__(
        self, *, command: bool = False, counted: bool = False, mixed: bool = False
    ) -> None:
        super().__init__(counted=counted)
        if not mixed:
            self.files.clear()
            self.symbols.clear()
            self.sites.clear()
        self.api = "proj/cmd/send/main.go" if command else "proj/delivery.go"
        self.body = "proj/internal/codec.go" if command else "proj/codec.go"
        self.go_test = "proj/internal/codec_test.go" if command else "proj/delivery_test.go"
        entry, target = ("main", "Encode") if command else ("Send", "encode")
        tested = target if command else entry
        self.files.update(
            {
                "proj/go.mod": "module example.org/dispatch",
                self.api: (
                    'package main\nimport "example.org/dispatch/internal"\nfunc main() { internal.Encode() }'
                    if command
                    else "package dispatch\n\nfunc Send() string { return encode() }"
                ),
                self.body: ("package internal" if command else "package dispatch")
                + f'\nfunc {target}() string {{ return "ok" }}',
                self.go_test: ("package internal" if command else "package dispatch")
                + f'\nimport "testing"\nfunc TestDelivery(t *testing.T) {{ if {tested}() != "ok" {{ t.Fail() }} }}',
            }
        )
        ids = {}
        for path in (self.api, self.body, self.go_test):
            for symbol in parse_go(path, self.files[path].encode()).symbols:
                row = _span(path, symbol.name, symbol.start_line)
                ids[symbol.name] = symbol.id
                row.update(
                    kind=symbol.kind,
                    symbol_id=symbol.id,
                    qualified_name=symbol.qualified_name,
                    end_line=symbol.end_line,
                )
                self.symbols.append(row)
        self.sites.extend(
            [
                _site(self.api, ids[entry], ids[target]),
                _site(self.go_test, ids["TestDelivery"], ids[tested]),
            ]
        )
        if counted:
            self.summaries[0]["scope_path"] = self.api

    async def live_paths_named(self, *args: Any, **kw: Any) -> list[str]:
        return [p for p in self.files if p.rsplit("/", 1)[-1] == args[2]]

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        if kw["direction"] == "callers":
            assert kw["tests_only"]
            return [
                r
                for r in self.sites
                if r["to_symbol_id"] in ids and r["path"] in (self.test, self.go_test)
            ]
        return await super().edges_for_symbols(org, ns, ids, **kw)


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("counted", [False, True])
async def test_go_tour_uses_indexed_command_or_export_and_test(
    command: bool, counted: bool
) -> None:
    repo = _Go(command=command, counted=counted)
    text = await repo.render()
    assert repo.api in text and repo.body in text and repo.go_test in text
    assert "TestDelivery" in text
    if command:
        assert "main` calls `3 → proj/internal/codec.go:2 Encode" in text
        assert "TestDelivery` calls `Encode`" in text
        assert ("Go command" in text) == (not counted)
    else:
        assert "Send` calls `3 → proj/codec.go:2 encode" in text
        assert "TestDelivery` calls `Send`" in text
    if counted:
        orig = "\n".join(blend_map_entries(repo.summaries, repo.callers, {}))
        assert text.endswith(
            "\n".join(blend_map_entries(repo.summaries, repo.callers, {}, compact=True))
        )
        assert reply_chars(text.split("\n", 1)[1]) <= reply_chars(orig)


@pytest.mark.parametrize(
    "fault",
    [
        "no module",
        "other module",
        "private",
        "method",
        "unresolved",
        "wrong language",
        "not a test",
        "test helper",
        "declaration",
    ],
)
async def test_go_incomplete_evidence_keeps_the_plain_map(fault: str) -> None:
    repo = _Go()
    if fault == "no module":
        del repo.files["proj/go.mod"]
    if fault == "other module":
        repo.files["other/go.mod"] = repo.files.pop("proj/go.mod")
    if fault == "private":
        repo.symbols[0]["qualified_name"] = "proj.dispatch::send"
    if fault == "method":
        repo.symbols[0]["qualified_name"] = "proj.dispatch::sender::Send"
    if fault == "unresolved":
        repo.sites[0]["confidence"] = 0.6
    if fault == "wrong language":
        repo.files[repo.test] = repo.files.pop(repo.go_test)
        repo.sites[1]["path"] = repo.test
        repo.symbols[2].update(name="test_send", path=repo.test)
    if fault == "not a test":
        repo.symbols[2]["name"] = "Testhelper"
    if fault == "test helper":
        repo.symbols[2]["qualified_name"] = "proj.dispatch::Suite::TestDelivery"
    if fault == "declaration":
        repo.files[repo.body] = "package dispatch\nfunc encode() string"
    assert "Runtime tour" not in await repo.render()


async def test_mixed_tour_keeps_each_test_in_its_own_language() -> None:
    repo = _Go(mixed=True)
    text = await repo.render()
    assert "test_roundtrip` calls `send`" in text
    assert "TestDelivery` calls `Send`" in text
    assert text.count("## Runtime tour") == 1


def test_go_local_replacement_can_open_a_library_outside_the_command_module() -> None:
    files = [
        "app/main.go",
        "lib/numbers.go",
        "lib/codec_test.go",
        "vendor/wrong.go",
        "other/run.go",
    ]
    manifests = {"app/go.mod": "module local/app\nreplace local/codec => ../lib"}
    assert package.go_paths(manifests, files) == ["app/main.go", "lib/numbers.go"]


def test_go_ignored_directories_cannot_displace_the_library() -> None:
    files = ["_examples/cmd/main.go", ".generated/main.go", "testdata/helper.go", "api.go"]
    assert package.go_paths({"go.mod": "module local/api"}, files) == ["api.go"]


@pytest.mark.parametrize("counted", [False, True])
async def test_callback_body_is_not_an_immediate_call(counted: bool) -> None:
    repo = _Go(counted=counted)
    repo.files[repo.api] = (
        "package dispatch\n\nfunc Send() func() string { return func() string { return encode() } }"
    )
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize(
    "fault",
    ["bodyless", "interface", "ignored", "test callback", "split literal", "comment", "other name"],
)
async def test_go_requires_bodies_and_immediate_calls(fault: str, counted: bool) -> None:
    repo = _Go(counted=counted)
    if fault == "bodyless":
        repo.files[repo.body] = "package dispatch\nfunc encode() interface{}"
    if fault == "interface":
        repo.files[repo.body] = "package dispatch\ntype Codec interface { encode() string }"
        repo.symbols[1]["kind"] = "method"
    if fault == "ignored":
        path = "proj/_delivery_test.go"
        repo.files[path] = repo.files.pop(repo.go_test)
        repo.symbols[2]["path"] = repo.sites[1]["path"] = repo.go_test = path
    if fault == "test callback":
        repo.files[repo.go_test] = (
            'package dispatch\nimport "testing"\n'
            "func TestDelivery(t *testing.T) { _ = func() string { return Send() } }"
        )
    if fault in ("split literal", "comment"):
        space = "\n" if fault == "split literal" else " /* anonymous */ "
        repo.files[repo.api] = (
            "package dispatch\n\nfunc Send() { _ = func" + space + "() string { return encode() } }"
        )
        repo.symbols[0]["end_line"] = repo.sites[0]["line"] = 3 + space.count("\n")
    if fault == "other name":
        repo.files[repo.api] = repo.files[repo.api].replace("encode()", "other()")
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


async def test_go_direct_call_after_a_callback_stays_eligible() -> None:
    repo = _Go()
    repo.files[repo.api] = (
        "package dispatch\n\nfunc Send() string { _ = func() {}; return encode() }"
    )
    assert "Send` calls `3 → proj/codec.go:2 encode" in await repo.render()


@pytest.mark.parametrize("nested", [False, True])
async def test_indexed_go_test_must_own_its_call(nested: bool) -> None:
    from server.code.domain.extract.edges_treesitter import extract_edges_and_misses

    repo = _Go()
    inner = "_ = func() string { return Send() }" if nested else "Send()"
    repo.files[repo.go_test] = (
        'package dispatch\nimport "testing"\nfunc TestDelivery(t *testing.T) { ' + inner + " }"
    )
    table = {s["name"]: [(s["symbol_id"], s["qualified_name"], s["kind"])] for s in repo.symbols}
    repo.sites.clear()
    for path in (repo.api, repo.go_test):
        parsed = parse_go(path, repo.files[path].encode())
        edges, _ = extract_edges_and_misses(parsed, table)
        for edge in edges:
            if edge.edge_kind == "calls":
                site = _site(path, edge.from_symbol_id, edge.to_symbol_id)
                site.update(line=edge.line, confidence=edge.confidence)
                repo.sites.append(site)
    assert len(repo.sites) == 2
    assert ("Runtime tour" in await repo.render()) == (not nested)


async def test_function_typed_parameter_does_not_hide_a_direct_call() -> None:
    repo = _Go()
    repo.files[repo.api] = "package dispatch\n\nfunc Send(fn ...func()) string { return encode() }"
    assert "Send` calls `3 → proj/codec.go:2 encode" in await repo.render()


@pytest.mark.parametrize("counted", [False, True])
async def test_go_same_name_in_a_callback_cannot_prove_a_direct_call(counted: bool) -> None:
    repo = _Go(counted=counted)
    repo.files[repo.go_test] = (
        'package dispatch\nimport ("testing"; "reflect")\n'
        "func TestDelivery(t *testing.T) { _ = func() { Send() }; "
        "reflect.ValueOf(make(chan int, 1)).Send(reflect.ValueOf(1)) }"
    )
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


@pytest.mark.parametrize("counted", [False, True])
async def test_go_direct_use_after_a_nested_use_needs_its_own_edge(counted: bool) -> None:
    repo = _Go(counted=counted)
    repo.files[repo.go_test] = (
        'package dispatch\nimport "testing"\n'
        "func TestDelivery(t *testing.T) { _ = func() { Send() }\nSend() }"
    )
    repo.symbols[2]["end_line"] = 4
    assert "TestDelivery" not in await repo.render()
    repo.sites.append({**repo.sites[1], "line": 4})
    assert "TestDelivery` calls `Send` at `4 Send()" in await repo.render()


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize("index_error", ["", "skipped"])
async def test_tiny_module_uses_only_its_live_indexed_blob(
    monkeypatch: pytest.MonkeyPatch, counted: bool, index_error: str
) -> None:
    from server.code.app import orientation

    class Tiny(_Go):
        async def file_rows_for_paths(
            self, org: str, ns: str, paths: list[str]
        ) -> dict[str, dict[str, Any]]:
            return {
                "proj/go.mod": {"chunk_count": 0, "index_error": index_error, "blob_sha": "a" * 40}
            }

    async def present(*args: Any) -> str:
        return "/mirror"

    async def read(path: str, ids: list[str], **kw: Any) -> dict[str, bytes]:
        assert path == "/mirror"
        assert not ids or (not index_error and ids == ["a" * 40])
        return {i: b"module example.org/tiny\n" for i in ids}

    monkeypatch.setattr(orientation, "present_dir", present)
    monkeypatch.setattr(orientation.gitrepo, "read_blobs", read)
    repo = Tiny(counted=counted)
    del repo.files["proj/go.mod"]

    async def manifests(*args: Any, **kwargs: Any) -> list[str]:
        return ["proj/go.mod"] if args[2] == "go.mod" else []

    monkeypatch.setattr(repo, "live_paths_named", manifests)
    assert ("TestDelivery" in await repo.render()) == (not index_error)


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize(
    ("name", "argument", "test"),
    [
        ("TestMain", "m *testing.M", False),
        ("TestMain", "t *testing.T", True),
        ("TestÉtiquette", "t *alias.T", True),
        ("Testétiquette", "t *testing.T", False),
        ("TestSend", "", False),
        ("TestSend", "first, second *testing.T", False),
    ],
)
async def test_go_requires_a_test_function_instead_of_a_suite_or_helper(
    counted: bool, name: str, argument: str, test: bool
) -> None:
    repo = _Go(counted=counted)
    repo.symbols[2].update(name=name, qualified_name=f"proj.dispatch::{name}")
    repo.files[repo.go_test] = (
        'package dispatch\nimport "testing"\n' + f"func {name}({argument}) {{ Send() }}"
    )
    assert (repo.go_test in await repo.render()) == test


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize("call", ["(Send)()", "Send[int](nil)"])
async def test_go_callable_forms_follow_the_extractor(counted: bool, call: str) -> None:
    repo = _Go(counted=counted)
    prefix = 'package dispatch\nimport "testing"\nfunc TestDelivery(t *testing.T) { '
    repo.files[repo.go_test] = prefix + call + " }"
    assert "TestDelivery" in await repo.render()
    repo.files[repo.go_test] = prefix + "_ = func() { " + call + " }; other.Send() }"
    assert "TestDelivery" not in await repo.render()


@pytest.mark.parametrize("command", [False, True])
async def test_go_entries_survive_a_page_of_generated_code(command: bool) -> None:
    class Large(_Go):
        async def list_files(
            self, org: str, ns: str, **kw: Any
        ) -> tuple[list[dict[str, Any]], int]:
            if kw["glob_re"] == r"\.go$":
                return [{"path": f"generated/{i}.pb.go"} for i in range(400)], 500
            return await super().list_files(org, ns, **kw)

    assert "TestDelivery" in await Large(command=command).render()


def test_ranked_python_candidate_survives_go_hubs() -> None:
    from server.code.domain.orientation import ranked_entries

    rows = [{"scope_path": f"internal/{n}.go"} for n in range(24)]
    rows.extend({"scope_path": f"lib/{n}.go"} for n in range(24))
    result = ranked_entries(rows, [{"path": "parcel/cli.py"}])
    assert "parcel/cli.py" in result
    assert "internal/0.go" not in result
    assert len(result) == 25


@pytest.mark.parametrize("counted", [False, True])
async def test_direct_go_entry_after_callback_needs_its_own_indexed_site(counted: bool) -> None:
    repo = _Go(counted=counted)
    repo.files[repo.api] = (
        "package dispatch\n\nfunc Send() string { _ = func() string { return encode() }\n"
        "return encode() }"
    )
    repo.symbols[0]["end_line"] = 4
    assert "TestDelivery" not in await repo.render()
    repo.sites.append({**repo.sites[0], "line": 4})
    assert "Send` calls `4 → proj/codec.go:2 encode" in await repo.render()


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize("binding", ["parameter", "test local", "variable", "range"])
async def test_shadowed_name_cannot_prove_a_go_call(binding: str, counted: bool) -> None:
    repo = _Go(counted=counted)
    if binding == "parameter":
        repo.files[repo.api] = (
            "package dispatch\n\nfunc Send(encode func() string) string { return encode() }"
        )
    elif binding == "test local":
        repo.files[repo.go_test] = (
            'package dispatch\nimport "testing"\n'
            "func TestDelivery(t *testing.T) { Send := func() {}; Send() }"
        )
    elif binding == "variable":
        repo.files[repo.api] = (
            "package dispatch\n\nfunc Send() string { var encode = fallback; return encode() }"
        )
    else:
        repo.files[repo.api] = (
            "package dispatch\n\nfunc Send() { for _, encode := range codecs { encode() } }"
        )
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize("call", ["internal.Encode()", "(internal.Encode)()"])
async def test_local_value_can_hide_an_imported_go_package(call: str, counted: bool) -> None:
    repo = _Go(command=True, counted=counted)
    repo.files[repo.api] = (
        'package main\nimport "example.org/dispatch/internal"\n'
        "func main() { _ = internal.Encode; internal := struct{ Encode func() }{func(){}}; "
        + call
        + " }"
    )
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize("parameter", ["encode", "T"])
async def test_go_receiver_type_conversion_is_not_a_package_call(
    parameter: str, counted: bool
) -> None:
    repo = _Go(counted=counted)
    repo.files[repo.api] = (
        "package dispatch\ntype Sender[T ~int] struct{}\n"
        f"func (s Sender[{parameter}]) Send() {{ _ = encode(0) }}"
    )
    repo.symbols[0]["qualified_name"] = "proj.dispatch::Sender::Send"
    repo.files[repo.body] = "package dispatch\nfunc encode(x int) int { return 1 }"
    repo.files[repo.go_test] = (
        'package dispatch\nimport "testing"\n'
        "func TestDelivery(t *testing.T) { s := Sender[int]{}; s.Send() }"
    )
    assert ("TestDelivery" in await repo.render()) == (parameter != "encode")
