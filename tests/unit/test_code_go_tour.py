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
