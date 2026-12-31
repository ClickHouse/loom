"""Package tours need a live call on both sides of the example."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.code.app.context import blend_map_entries
from server.code.domain import package_tour as package
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.units import estimate_tokens, reply_chars
from tests.unit.test_code_orientation import _CountedProject, _graph_only  # noqa: F401

pytestmark = pytest.mark.usefixtures("_graph_only")


class _Package(_CountedProject):
    def __init__(self, *, counted: bool = False) -> None:
        super().__init__()
        self.entry = "lib/parcel/cli.py"
        self.impl = "lib/parcel/codec.py"
        self.test = "tests/test_delivery.py"
        self.files = {
            "pyproject.toml": '[project.scripts]\nparcel = "parcel.cli:send"\n'
            '[tool.setuptools.package-dir]\n"" = "lib"',
            self.entry: "from .codec import encode\ndef send(x):\n    return encode(x)",
            self.impl: "def encode(x):\n    return x.upper()",
            self.test: "from parcel.cli import send\ndef test_roundtrip():\n    assert send('a') == 'A'",
        }
        self.symbols = [
            _span(self.entry, "send", 2),
            _span(self.impl, "encode", 1),
            _span(self.test, "test_roundtrip", 2),
        ]
        self.sites = [
            _site(self.entry, "send", "encode"),
            _site(self.test, "test_roundtrip", "send"),
        ]
        self.summaries = self.summaries if counted else []
        self.callers = self.callers if counted else []
        if counted:
            self.summaries[0]["scope_path"] = self.entry

    async def list_files(self, org: str, ns: str, **kw: Any) -> tuple[list[dict[str, Any]], int]:
        files = [{"path": p} for p in self.files if re.search(kw["glob_re"], p)]
        return files, len(files)

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths) & self.files.keys()

    async def chunks_for_paths(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw["source_only"]
        return [
            dict(path=p, kind="file", start_line=1, end_line=text.count("\n") + 1, content=text)
            for p, text in self.files.items()
            if p in args[3]
        ]

    async def outline_rows_for_paths(
        self, org: str, ns: str, paths: list[str], **kw: Any
    ) -> tuple[dict[str, Any], str]:
        return {p: [r for r in self.symbols if r["path"] == p] for p in paths}, ""

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        assert len(ids) <= 500 and kw["edge_kinds"] == ["calls"] and kw["min_confidence"] >= 0.9
        if kw["direction"] == "callers":
            assert kw["tests_only"]
            return [r for r in self.sites if r["to_symbol_id"] in ids and r["path"] == self.test]
        return [r for r in self.sites if r["from_symbol_id"] in ids]

    async def symbols_by_ids(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        assert kw["collapse"] is False and len(ids) <= 500
        return [r for r in self.symbols if r["symbol_id"] in ids]


def _span(path: str, name: str, start: int) -> dict[str, Any]:
    return dict(
        symbol_id=name,
        name=name,
        kind="function",
        qualified_name=f"{module_scope(path)}::{name}",
        start_line=start,
        end_line=start + 1,
        path=path,
        tier="treesitter",
    )


def _site(path: str, caller: str, target: str) -> dict[str, Any]:
    return dict(
        from_symbol_id=caller,
        to_symbol_id=target,
        path=path,
        line=3,
        confidence=1.0,
        tier="treesitter",
    )


async def test_python_tour_follows_script_under_declared_source_root() -> None:
    repo = _Package()
    text = await repo.render()
    assert "command declared at `pyproject.toml:2`" in text
    assert "cli.py:2 send` calls `3 → lib/parcel/codec.py:1 encode" in text
    assert "test_delivery.py:2 test_roundtrip` calls `send`" in text
    assert "3 assert send('a')" in text
    assert "Runtime tour" not in await repo.render(estimate_tokens(text) // 2)
    assert "Runtime tour" not in await repo.render(prefix="lib/")


async def test_python_library_needs_no_command() -> None:
    repo = _Package()
    del repo.files["pyproject.toml"]
    text = await repo.render()
    assert "entry candidate" in text and "command declared" not in text
    assert "3 return encode(x)" in text
    assert "2 return x.upper()" in text


async def test_ranked_example_preserves_counts_order_and_budget() -> None:
    repo = _Package(counted=True)
    text = await repo.render()
    assert "## Indexed calls" in text and "test_roundtrip" in text
    original = "\n".join(blend_map_entries(repo.summaries, repo.callers, {}))
    counts = "\n".join(blend_map_entries(repo.summaries, repo.callers, {}, compact=True))
    assert text.endswith(counts)
    combined = text.split("\n", 1)[1]
    assert len(combined) <= len(original) and reply_chars(combined) <= reply_chars(original)
    repo.summaries[0]["summary"] = "Parcel."
    assert "## Indexed calls" not in await repo.render()


@pytest.mark.parametrize("counted", [False, True])
@pytest.mark.parametrize(
    "fault",
    [
        "no site",
        "no test",
        "weak",
        "variable",
        "class",
        "stub",
        "stub with trailing comment",
        "wrong path",
        "stale",
        "compiler",
        "duplicate",
        "removed",
        "unrelated",
        "helper",
        "empty",
    ],
)
async def test_package_map_falls_back_on_missing_evidence(fault: str, counted: bool) -> None:
    repo = _Package(counted=counted)
    if fault == "no site":
        repo.sites.pop(0)
    if fault == "no test":
        repo.sites.pop()
    if fault == "class":
        repo.symbols[2]["kind"] = "class"
    if fault == "stub with trailing comment":
        repo.files[repo.impl] = "def encode(x):\n    ...\n    # abstract"
        repo.symbols[1]["end_line"] = 3
    if fault == "stub":
        repo.files[repo.impl] = "def encode(x):\n    ...  # abstract"
    if fault == "variable":
        repo.symbols[1]["kind"] = "variable"
    if fault == "weak":
        repo.sites[0]["confidence"] = 0.6
    if fault == "wrong path":
        repo.sites[0]["path"] = repo.impl
    if fault == "stale":
        repo.sites[1]["line"] = 4
    if fault == "compiler":
        repo.sites[1]["tier"] = "scip"
    if fault == "duplicate":
        repo.symbols.append(repo.symbols[1].copy())
    if fault == "removed":
        del repo.files[repo.test]
    if fault == "unrelated":
        repo.sites[1]["to_symbol_id"] = "other"
    if fault == "helper":
        repo.symbols[2]["name"] = "fixture"
    if fault == "empty":
        repo.files[repo.impl] = ""
    text = await repo.render()
    assert "Runtime tour" not in text and "## Indexed calls" not in text
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, repo.callers, {})


def test_python_resolution_uses_the_first_present_module_per_declaration() -> None:
    candidates = package.python_scripts(
        {"setup.cfg": "[options.entry_points]\nconsole_scripts =\n    parcel = parcel:send"}
    )
    chosen = package.resolved_scripts(candidates, {"parcel/__init__.py", "parcel.py"})
    assert list(chosen) == ["parcel/__init__.py"]


async def test_tight_count_map_keeps_both_call_sites_or_neither() -> None:
    repo = _Package(counted=True)
    repo.callers.clear()
    repo.summaries = repo.summaries[:32]
    text = await repo.render()
    assert "## Indexed calls" in text
    assert "lib/parcel/cli.py:3 send" in text
    assert "lib/parcel/codec.py:1 encode" in text
    assert "tests/test_delivery.py:3" in text
    assert "test_roundtrip" not in text
    repo.summaries = repo.summaries[:8]
    text = await repo.render()
    assert text.splitlines()[1:] == blend_map_entries(repo.summaries, [], {})


async def test_a_test_can_call_the_implementation_directly() -> None:
    repo = _Package()
    repo.files[repo.test] = (
        "from parcel.codec import encode\ndef test_roundtrip():\n    assert encode('a') == 'A'"
    )
    repo.sites[1]["to_symbol_id"] = "encode"
    text = await repo.render()
    assert "test_roundtrip` calls `encode`" in text
    assert "test_roundtrip` calls `send`" not in text


def test_script_search_order_is_local_to_each_command() -> None:
    scripts = package.python_scripts(
        {
            "setup.py": 'setup(entry_points={"console_scripts": ["one = src.pkg.cli:start", "two = pkg.cli:run"]})'
        }
    )
    chosen = package.resolved_scripts(scripts, {"pkg/cli.py", "src/pkg/cli.py"})
    assert chosen == {
        "src/pkg/cli.py": {"src.pkg.cli::start": "setup.py:1"},
        "pkg/cli.py": {"pkg.cli::run": "setup.py:1"},
    }


async def test_mcp_explains_indexed_calls_only_for_the_full_tour() -> None:
    from server.transport.code_lean import tour_evidence

    async def evidence(counted: bool) -> dict[str, Any]:
        text = await _Package(counted=counted).render()
        return tour_evidence(
            {"source": "orientation", "context": "Indexed commit abc123\n" + text}, {}
        )

    full = await evidence(False)
    assert full["next"]["action"] == "answer"
    assert "Tests call the entry or implementation" in full["evidence"]["selection"]
    assert "next" not in await evidence(True)


async def test_parser_confidence_survives_the_float32_store_on_both_legs() -> None:
    from server.core.numbers import float32

    repo = _Package()
    for site in repo.sites:
        site["confidence"] = float32(0.9)
    assert "## Runtime tour" in await repo.render()


def test_other_projects_cannot_supply_the_source_root_of_a_command() -> None:
    commands = package.python_scripts(
        {
            "pyproject.toml": '[project.scripts]\nparcel = "parcel.cli:send"',
            "setup.cfg": "[options]\npackage_dir =\n    =lib",
            "other/pyproject.toml": '[project]\nname = "other"',
        }
    )
    assert not package.resolved_scripts(commands, {"other/parcel/cli.py"})
    assert package.resolved_scripts(commands, {"lib/parcel/cli.py"})


async def test_retained_setup_cfg_preserves_indented_package_and_command() -> None:
    repo = _Package()
    del repo.files["pyproject.toml"]
    repo.files["setup.cfg"] = (
        "[options]\npackage_dir =\n    =lib\n"
        "[options.entry_points]\nconsole_scripts =\n    parcel = parcel.cli:send"
    )
    assert "command declared at `setup.cfg:6`" in await repo.render()


def test_disabled_commands_are_not_declarations() -> None:
    commands = package.python_scripts(
        {
            "setup.py": 'setup(entry_points={"console_scripts": [\n'
            '  # "old = parcel.cli:send",\n'
            '  "active = parcel.cli:run", # "other = parcel.cli:skip"\n]})'
        }
    )
    assert package.resolved_scripts(commands, {"parcel/cli.py"}) == {
        "parcel/cli.py": {"parcel.cli::run": "setup.py:3"}
    }


def test_nested_manifest_can_declare_a_sibling_root() -> None:
    commands = package.python_scripts(
        {
            "packaging/pyproject.toml": '[project.scripts]\nparcel = "parcel.cli:send"\n'
            '[tool.setuptools]\npackage-dir = {"" = "../lib"}'
        }
    )
    assert package.resolved_scripts(commands, {"parcel/cli.py", "lib/parcel/cli.py"}) == {
        "lib/parcel/cli.py": {"lib.parcel.cli::send": "packaging/pyproject.toml:2"}
    }


def test_cfg_commands_stay_in_the_declaring_group() -> None:
    scripts = package.python_scripts(
        {
            "setup.cfg": "[options.entry_points]\nconsole_scripts =\n    parcel = parcel.cli:run\n"
            "my.plugins =\n    fmt = parcel.formatters:render\n"
            "gui_scripts =\n    viewer = parcel.cli:view"
        }
    )
    assert package.resolved_scripts(scripts, {"parcel/cli.py", "parcel/formatters.py"}) == {
        "parcel/cli.py": {"parcel.cli::run": "setup.cfg:3", "parcel.cli::view": "setup.cfg:7"}
    }


def test_declared_root_precedes_conventional_paths() -> None:
    scripts = package.python_scripts(
        {
            "setup.cfg": "[options]\npackage_dir =\n    =lib\n"
            "[options.entry_points]\nconsole_scripts =\n    parcel = parcel.cli:send"
        }
    )
    assert package.resolved_scripts(
        scripts, {"parcel/cli.py", "src/parcel/cli.py", "lib/parcel/cli.py"}
    ) == {"lib/parcel/cli.py": {"lib.parcel.cli::send": "setup.cfg:6"}}


@pytest.mark.parametrize("compact", [True, False])
def test_crlf_ellipsis_is_not_an_implementation(compact: bool) -> None:
    repo = _Package()
    entry, target, test = repo.symbols
    entry["manifest"] = None
    route = package.Route(entry, repo.sites[0], target, test, repo.sites[1])
    source = {path: dict(enumerate(text.split("\n"), 1)) for path, text in repo.files.items()}
    source[repo.impl] = {1: "def encode(x):\r", 2: "    ...\r"}
    assert not package.render([route], source, compact=compact, token_budget=4000)


def test_parent_package_root_matches_repo_relative_paths() -> None:
    commands = package.python_scripts(
        {
            "packaging/pyproject.toml": '[project.scripts]\nparcel = "parcel.cli:send"\n'
            '[tool.setuptools]\npackage-dir = {"" = ".."}'
        }
    )
    assert package.resolved_scripts(commands, {"parcel/cli.py"}) == {
        "parcel/cli.py": {"parcel.cli::send": "packaging/pyproject.toml:2"}
    }


def test_doc_examples_and_unused_groups_cannot_supply_command_locations() -> None:
    commands = package.python_scripts(
        {
            "pyproject.toml": "[project]\ndescription = '''\n[project.scripts]\n"
            'old = "parcel.cli:send"\n\'\'\'\n[project.gui-scripts]\nui = "parcel.cli:view"',
            "setup.py": 'old = {"console_scripts": ["old = parcel.cli:send"]}\n'
            'setup(name="parcel", entry_points={"console_scripts": ["live = parcel.cli:run"]})',
        }
    )
    assert package.resolved_scripts(commands, {"parcel/cli.py"}) == {
        "parcel/cli.py": {"parcel.cli::view": "pyproject.toml:7", "parcel.cli::run": "setup.py:2"}
    }


@pytest.mark.parametrize(
    "manifest",
    [
        {
            "pyproject.toml": '[project.scripts]\nparcel = "parcel.cli:send"\n'
            '[tool.pytest.ini_options]\npythonpath = ["doubles"]\n'
            '[tool.setuptools]\npackage-dir = {"" = "."}'
        },
        {
            "setup.cfg": "[tool:pytest]\npythonpath = doubles\n"
            "[options.entry_points]\nconsole_scripts =\n    parcel = parcel.cli:send"
        },
    ],
)
def test_pytest_import_path_cannot_supply_the_installed_command(manifest: dict[str, str]) -> None:
    scripts = package.python_scripts(manifest)
    chosen = package.resolved_scripts(scripts, {"parcel/cli.py", "doubles/parcel/cli.py"})
    assert list(chosen) == ["parcel/cli.py"]
    assert not package.resolved_scripts(scripts, {"doubles/parcel/cli.py"})


@pytest.mark.parametrize("suffix", [' + "_now"', ' "_now"'])
def test_setup_script_expressions_are_not_literal_targets(suffix: str) -> None:
    text = 'setup(entry_points={"console_scripts": ["parcel = parcel.cli:send"' + suffix + "]})"
    assert not package.python_scripts({"setup.py": text})


def test_setup_docstring_cannot_change_the_command_root() -> None:
    text = (
        "'''package_dir = {\"\": \"doubles\"}'''\n"
        'setup(package_dir={"": "lib"}, entry_points={"console_scripts": ["parcel = parcel.cli:send"]})'
    )
    scripts = package.python_scripts({"setup.py": text})
    chosen = package.resolved_scripts(scripts, {"lib/parcel/cli.py", "doubles/parcel/cli.py"})
    assert list(chosen) == ["lib/parcel/cli.py"]


@pytest.mark.parametrize(
    "pytest",
    [
        '[tool.pytest.ini_options]\n"pythonpath" = ["doubles"]',
        'tool.pytest.ini_options.pythonpath = ["doubles"]',
    ],
)
def test_pytest_toml_spelling_does_not_change_command_roots(pytest: str) -> None:
    scripts = package.python_scripts(
        {"pyproject.toml": pytest + '\n[project.scripts]\nparcel = "parcel.cli:send"'}
    )
    assert not package.resolved_scripts(scripts, {"doubles/parcel/cli.py"})


def test_setup_description_cannot_supply_a_root() -> None:
    text = (
        'setup(long_description="package_dir = {\'\': \'doubles\'}", package_dir={"":"lib"},'
        'entry_points={"console_scripts":["parcel = parcel.cli:send"]})'
    )
    scripts = package.python_scripts({"setup.py": text})
    assert list(
        package.resolved_scripts(scripts, {"doubles/parcel/cli.py", "lib/parcel/cli.py"})
    ) == ["lib/parcel/cli.py"]


def test_conditional_script_lists_do_not_establish_a_command() -> None:
    text = 'setup(entry_points={"console_scripts":["parcel = parcel.cli:old"] if False else ["parcel = parcel.cli:send"]})'
    assert not package.python_scripts({"setup.py": text})


def test_repeated_script_in_toml_example_has_no_unique_location() -> None:
    script = '[project.scripts]\nparcel = "parcel.cli:send"'
    assert not package.python_scripts(
        {"pyproject.toml": script + "\n[tool.notes]\ntext = '''\n" + script + "\n'''"}
    )


async def test_weekly_heading_cannot_cut_a_complete_tour(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import fan_in

    repo = _Package()
    full = await repo.render()
    budget = estimate_tokens(full) + 2
    assert await repo.render(budget) == full

    async def stats(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            dict(qualified_name="parcel::send", fan_in_nontest=3, caller_files=2, path=repo.entry)
        ]

    monkeypatch.setattr(fan_in, "top_under", stats)
    assert await repo.render(budget) == full
    assert "parcel::send" in await repo.render()


@pytest.mark.parametrize(
    "files",
    [
        {
            "pyproject.toml": '[project.scripts]\nship = "parcel.cli:send"\n'
            '[tool.setuptools]\npackage-dir = {"" = "src", parcel = "lib/parcel"}'
        },
        {
            "setup.cfg": "[options]\npackage_dir =\n    =src\n    parcel = lib/parcel\n"
            "[options.entry_points]\nconsole_scripts =\n    ship = parcel.cli:send"
        },
        {
            "setup.py": 'setup(package_dir={"": "src", "parcel": "lib/parcel"},'
            ' entry_points={"console_scripts": ["ship = parcel.cli:send"]})'
        },
    ],
)
def test_named_package_dir_overrides_default_without_falling_through(files: dict[str, str]) -> None:
    scripts = package.python_scripts(files)
    other = {"parcel/cli.py", "src/parcel/cli.py"}
    assert list(package.resolved_scripts(scripts, other | {"lib/parcel/cli.py"})) == [
        "lib/parcel/cli.py"
    ]
    assert not package.resolved_scripts(scripts, other)


def test_unrelated_package_dir_does_not_supply_a_command() -> None:
    scripts = package.python_scripts(
        {
            "pyproject.toml": '[project.scripts]\nship = "parcel.cli:send"\n'
            '[tool.setuptools]\npackage-dir = {other = "lib/other"}'
        }
    )
    assert list(package.resolved_scripts(scripts, {"lib/parcel/cli.py", "parcel/cli.py"})) == [
        "parcel/cli.py"
    ]


def test_default_package_dir_does_not_fall_back_to_an_uninstalled_module() -> None:
    scripts = package.python_scripts(
        {
            "pyproject.toml": '[project.scripts]\nship = "parcel.cli:send"\n'
            '[tool.setuptools]\npackage-dir = {"" = "lib"}'
        }
    )
    assert not package.resolved_scripts(scripts, {"parcel/cli.py"})


def test_setup_ini_string_keeps_the_original_command_line() -> None:
    scripts = package.python_scripts(
        {"setup.py": 'setup(entry_points="""\n[console_scripts]\nship = parcel.cli:send\n""")'}
    )
    assert package.resolved_scripts(scripts, {"parcel/cli.py"}) == {
        "parcel/cli.py": {"parcel.cli::send": "setup.py:3"}
    }


def test_unrelated_dynamic_plugin_keeps_static_commands() -> None:
    scripts = package.python_scripts(
        {
            "setup.py": 'setup(package_dir={"":"lib"}, entry_points={"plug": [item()],\n'
            ' "console_scripts": [("ship = parcel.cli:send")]})'
        }
    )
    assert package.resolved_scripts(scripts, {"lib/parcel/cli.py"}) == {
        "lib/parcel/cli.py": {"lib.parcel.cli::send": "setup.py:2"}
    }


@pytest.mark.parametrize(
    ("directory", "init"), [("lib/parcel", "lib/parcel/__init__.py"), (".", "__init__.py")]
)
def test_named_package_target_uses_only_its_initializer(directory: str, init: str) -> None:
    scripts = package.python_scripts(
        {
            "pyproject.toml": '[project.scripts]\nship = "parcel:main"\n'
            f'[tool.setuptools]\npackage-dir = {{parcel = "{directory}"}}'
        }
    )
    assert not package.resolved_scripts(scripts, {"lib/parcel.py", "parcel.py"})
    assert list(package.resolved_scripts(scripts, {init, "lib/parcel.py"})) == [init]
