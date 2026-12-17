"""Oracle-driven project membership for the TypeScript tier.

The unit tests stub the oracle's JSON (`_MOD.run_oracle`): the scenarios run
without node. The integration tests parse the same fixtures with the real
TypeScript compiler through `tsconfig_files.mjs`, and skip when node or the
typescript package is absent.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_ts_projects.py"
_ORACLE = _SCRIPT.parent / "tsconfig_files.mjs"
_SPEC = importlib.util.spec_from_file_location("scip_ts_projects_oracle", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
discover_umbrella_projects = _MOD.discover_umbrella_projects
expanded_config_paths = _MOD.expanded_config_paths
is_umbrella_tsconfig = _MOD.is_umbrella_tsconfig
load_tsconfig = _MOD.load_tsconfig
member_emits_outside = _MOD.member_emits_outside
plan_project_runs = _MOD.plan_project_runs
write_plan = _MOD.write_plan
select_projects_for_delta = _MOD.select_projects_for_delta


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(root: Path) -> None:
    _git(root.parent, "init", "-q", str(root))
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")


def _entry(
    rel: str,
    files: list[str],
    refs: list[str] | None = None,
    declares: bool | None = None,
) -> dict[str, Any]:
    return {
        "path": rel,
        "fileNames": files,
        "projectReferences": refs or [],
        "wildcardDirectories": [],
        # the raw shape, not the parsed file set: an include that matches no
        # file yet still runs the indexer's own walk
        "declaresFiles": bool(files) if declares is None else declares,
        "parsed": True,
        "outputs": {},
        "errors": [],
    }


def _stub_oracle(monkeypatch: Any, entries: list[dict[str, Any]]) -> None:
    """Answer the oracle with hand-written records, no node."""
    monkeypatch.setattr(
        _MOD,
        "run_oracle",
        lambda checkout, configs, typescript=None: {
            "typescript": "stub",
            "fallback": None,
            "configs": entries,
        },
    )


# ---------------------------------------------------------------------------
# the conservative reader (used when the oracle cannot run)
# ---------------------------------------------------------------------------


def test_solution_style_shape_reads_from_the_text_alone() -> None:
    assert is_umbrella_tsconfig({"files": [], "references": [{"path": "packages/app"}]})
    assert is_umbrella_tsconfig({"files": [], "include": [], "references": [{"path": "a"}]})
    assert not is_umbrella_tsconfig(
        {"files": [], "include": ["src"], "references": [{"path": "a"}]}
    )
    assert not is_umbrella_tsconfig({"references": [{"path": "packages/app"}]})


def test_load_tsconfig_tolerates_comments_and_trailing_commas(tmp_path: Path) -> None:
    path = tmp_path / "tsconfig.json"
    path.write_text(
        """{
  // solution-style root
  "files": [],
  "references": [
    { "path": "packages/app" },
  ],
}
"""
    )
    data = load_tsconfig(path)
    assert data["files"] == []
    assert data["references"][0]["path"] == "packages/app"


def _solution_repo(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _init_repo(tmp_path)


def test_a_root_that_is_not_valid_json_is_rejected(tmp_path: Path, monkeypatch: Any) -> None:
    _write(tmp_path, "tsconfig.json", "[1, 2]")
    _init_repo(tmp_path)
    monkeypatch.setattr(_MOD, "run_oracle", lambda *a, **k: None)
    assert discover_umbrella_projects(tmp_path) == []


def test_discovery_without_the_oracle_reads_the_references_conservatively(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """No node: the raw JSON still names the members; the root's own files
    stay unclaimed, because the tier cannot tell which files they are."""
    _solution_repo(tmp_path)
    monkeypatch.setattr(_MOD, "run_oracle", lambda *a, **k: None)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib"]


def test_a_bom_prefixed_umbrella_root_is_discovered(tmp_path: Path, monkeypatch: Any) -> None:
    _solution_repo(tmp_path)
    (tmp_path / "tsconfig.json").write_bytes(
        b"\xef\xbb\xbf" + (tmp_path / "tsconfig.json").read_bytes()
    )
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["packages/app", "packages/lib"]),
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
            _entry("packages/lib/tsconfig.json", ["packages/lib/src/b.ts"]),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib"]


# ---------------------------------------------------------------------------
# discovery through the stub oracle
# ---------------------------------------------------------------------------


def test_solution_style_root_expands_to_its_referenced_members(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A root with references and no files of its own indexes its members."""
    _solution_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["packages/app", "packages/lib"]),
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
            _entry("packages/lib/tsconfig.json", ["packages/lib/src/b.ts"]),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib"]


def test_an_include_style_root_expands_to_the_members_it_reaches(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The root's parsed files are covered by member configs beneath it: the
    members replace the root, and the root keeps its own files as a member."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src", "e2e"]}))
    _write(tmp_path, "src/main.ts", "export const m = 1;\n")
    _write(tmp_path, "e2e/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "e2e/test.ts", "export const t = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", ["src/main.ts", "e2e/test.ts"], declares=True),
            _entry("e2e/tsconfig.json", ["e2e/test.ts"]),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["e2e", "."]


def test_nested_umbrellas_expand_to_their_own_members(tmp_path: Path, monkeypatch: Any) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages"}]}),
    )
    _write(
        tmp_path,
        "packages/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "app"}, {"path": "lib"}]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["packages"]),
            _entry(
                "packages/tsconfig.json",
                [],
                refs=["packages/app", "packages/lib"],
            ),
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
            _entry("packages/lib/tsconfig.json", ["packages/lib/src/b.ts"]),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib"]
    assert expanded_config_paths(tmp_path) == {"packages/tsconfig.json"}


def test_a_plain_root_tsconfig_is_not_expanded(tmp_path: Path, monkeypatch: Any) -> None:
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "src/main.ts", "export const m = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(monkeypatch, [_entry("tsconfig.json", ["src/main.ts"])])
    assert discover_umbrella_projects(tmp_path) == []


def test_node_modules_is_never_a_member(tmp_path: Path, monkeypatch: Any) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages/app"}]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "node_modules/pkg/tsconfig.json", json.dumps({"include": ["src"]}))
    _init_repo(tmp_path)
    seen: list[list[str]] = []

    def spy(checkout: Path, configs: list[str], typescript: str | None = None) -> dict:
        seen.append(list(configs))
        return {
            "typescript": "stub",
            "fallback": None,
            "configs": [
                _entry("tsconfig.json", [], refs=["packages/app"]),
                _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
            ],
        }

    monkeypatch.setattr(_MOD, "run_oracle", spy)
    assert discover_umbrella_projects(tmp_path) == ["packages/app"]
    assert all("node_modules/pkg/tsconfig.json" not in configs for configs in seen)


# ---------------------------------------------------------------------------
# the delta filter through the stub oracle
# ---------------------------------------------------------------------------


def _membership_repo(tmp_path: Path) -> list[dict[str, Any]]:
    """Two members and a shared file only `app` includes."""
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _write(tmp_path, "shared/util.ts", "export const u = 1;\n")
    _init_repo(tmp_path)
    return [
        _entry(
            "packages/app/tsconfig.json",
            ["packages/app/src/a.ts", "shared/util.ts"],
        ),
        _entry("packages/lib/tsconfig.json", ["packages/lib/src/b.ts"]),
    ]


def _membership_entries(tmp_path: Path) -> list[dict[str, Any]]:
    return _membership_repo(tmp_path)


def test_delta_selects_every_project_whose_parsed_files_hold_the_change(
    tmp_path: Path, monkeypatch: Any
) -> None:
    projects = ["packages/app", "packages/lib"]
    _stub_oracle(monkeypatch, _membership_repo(tmp_path))
    # the shared file is in app's parsed set only: app selects, lib does not
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["packages/lib/src/b.ts"], checkout=tmp_path) == [
        "packages/lib"
    ]
    # a file no project parses selects none on its own
    assert select_projects_for_delta(projects, ["tools/x.ts"], checkout=tmp_path) == []


def test_a_shared_config_or_lockfile_keeps_the_full_set() -> None:
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["tsconfig.base.json"]) == projects
    assert select_projects_for_delta(projects, ["pnpm-lock.yaml"]) == projects


def test_a_config_change_selects_its_project_and_its_referrers(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """`lib` references `app`; changing app's config rebuilds both, and a
    leaf member's own config still selects only its member."""
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "compilerOptions": {"strict": True}}),
    )
    _write(
        tmp_path,
        "packages/lib/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../app"}]}),
    )
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
            _entry(
                "packages/lib/tsconfig.json",
                ["packages/lib/src/b.ts"],
                refs=["packages/app"],
            ),
        ],
    )
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(
        projects, ["packages/app/tsconfig.json"], checkout=tmp_path
    ) == ["packages/app", "packages/lib"]
    assert select_projects_for_delta(
        projects, ["packages/lib/tsconfig.json"], checkout=tmp_path
    ) == ["packages/lib"]


def test_an_unparsable_config_keeps_the_full_set(tmp_path: Path, monkeypatch: Any) -> None:
    """The compiler refused the changed config: discovery may have walked it,
    so only the full set is safe."""
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "tools/tsconfig.json", "[1, 2]")
    _init_repo(tmp_path)
    broken = _entry("tools/tsconfig.json", [])
    broken.update({"parsed": False, "errors": ["Cannot read file"]})
    _stub_oracle(
        monkeypatch,
        [_entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]), broken],
    )
    assert select_projects_for_delta(
        ["packages/app"], ["tools/tsconfig.json"], checkout=tmp_path
    ) == ["packages/app"]


def test_a_typescript_path_no_member_holds_keeps_the_full_set_when_it_selects_one(
    tmp_path: Path, monkeypatch: Any
) -> None:
    projects = ["packages/app", "packages/lib"]
    _stub_oracle(monkeypatch, _membership_repo(tmp_path))
    assert (
        select_projects_for_delta(
            projects, ["tools/x.ts", "packages/app/src/a.ts"], checkout=tmp_path
        )
        == projects
    )
    assert select_projects_for_delta(projects, ["tools/x.ts"], checkout=tmp_path) == []


def test_a_member_stop_config_selects_only_its_member() -> None:
    projects = ["packages/app", "libs/core"]
    assert select_projects_for_delta(projects, ["libs/core/tsconfig.json"]) == ["libs/core"]


def test_a_collapsed_hub_selects_every_member_by_its_base_config() -> None:
    projects = ["hub", "other"]
    hub_umbrella = {"files": [], "references": [{"path": "../a"}, {"path": "../b"}]}
    hub_leaf = {"include": ["src"]}
    assert select_projects_for_delta(projects, ["hub/tsconfig.json"]) == ["hub"]
    assert (
        select_projects_for_delta(
            projects, ["hub/tsconfig.json"], {"hub/tsconfig.json": hub_umbrella}
        )
        == projects
    )
    assert select_projects_for_delta(
        projects, ["hub/tsconfig.json"], {"hub/tsconfig.json": hub_leaf}
    ) == ["hub"]


def test_a_dropped_reference_keeps_the_competing_emitters(tmp_path: Path, monkeypatch: Any) -> None:
    """`app` referenced `mid` at BASE and drops it now; `mid` emitted shared
    files into app's index, so the full set must reconvert the competing copy."""
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts", "shared/u.ts"]),
            _entry("packages/lib/tsconfig.json", ["packages/lib/src/b.ts", "shared/u.ts"]),
        ],
    )
    base = {"include": ["src"], "references": [{"path": "../mid"}]}
    assert select_projects_for_delta(
        ["packages/app", "packages/lib"],
        ["packages/app/tsconfig.json"],
        {"packages/app/tsconfig.json": base},
        checkout=tmp_path,
    ) == ["packages/app", "packages/lib"]


def test_non_typescript_changes_do_not_select_a_member(tmp_path: Path, monkeypatch: Any) -> None:
    projects = ["packages/app", "packages/lib"]
    _stub_oracle(monkeypatch, _membership_repo(tmp_path))
    assert select_projects_for_delta(projects, ["packages/app/README.md"], checkout=tmp_path) == []


def test_filter_drops_names_that_are_not_utf8(tmp_path: Path) -> None:
    changed = tmp_path / "changed.txt"
    changed.write_bytes(b"packages/app/src/a.ts\0bad-\xff-name.ts\0")
    rc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "filter",
            "--changed-file-list",
            str(changed),
            "--",
            "packages/app",
        ],
        capture_output=True,
    )
    assert rc.returncode == 0
    assert b"bad-" not in rc.stdout
    assert rc.stderr.count(b"warning: skipping a path that is not UTF-8") == 1


def test_a_nested_include_umbrella_keeps_its_own_residual_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A referenced include-style umbrella compiles files no child covers:
    it gets its own residual member attached to the referenced project."""
    _write(
        tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "packages"}]})
    )
    _write(tmp_path, "packages/tsconfig.json", json.dumps({"include": ["app", "extra"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/extra/x.ts", "export const x = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["packages"]),
            _entry(
                "packages/tsconfig.json",
                ["packages/app/src/a.ts", "packages/extra/x.ts"],
                declares=True,
            ),
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
        ],
    )
    members = discover_umbrella_projects(tmp_path)
    assert members == ["packages/app", "packages"]
    records = write_plan(tmp_path, members, members)
    generated = [record[1] for record in records if record[0] == "config"]
    assert len(generated) == 1
    config_path = Path(generated[0])
    assert config_path.parent == tmp_path / "packages"
    config = json.loads(config_path.read_text())
    assert config["extends"] == "./tsconfig.json"
    assert config["files"] == ["extra/x.ts"]
    for path in generated:
        Path(path).unlink()


def test_ancestor_compiled_files_a_child_excludes_stay_in_residual(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Coverage is the child's parsed fileNames, not its directory prefix:
    the ancestor's excluded file stays in the root member's generated config."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["sub"]}))
    _write(
        tmp_path,
        "sub/tsconfig.json",
        json.dumps({"include": ["*.ts"], "exclude": ["excluded.ts"]}),
    )
    _write(tmp_path, "sub/compiled.ts", "export const c = 1;\n")
    _write(tmp_path, "sub/excluded.ts", "export const e = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", ["sub/compiled.ts", "sub/excluded.ts"], declares=True),
            _entry("sub/tsconfig.json", ["sub/compiled.ts"], declares=True),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["sub", "."]
    records = write_plan(tmp_path, ["sub", "."], ["sub", "."])
    generated = [record[1] for record in records if record[0] == "config"]
    assert len(generated) == 1
    config = json.loads(Path(generated[0]).read_text())
    assert config["files"] == ["sub/excluded.ts"]
    for path in generated:
        Path(path).unlink()


def test_a_child_config_not_compiling_the_ancestor_file_does_not_cover_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A nested config whose parsed fileNames miss the ancestor's file is not a
    member covering it, even though the file lies under its directory."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["a", "b"]}))
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "a/a.ts", "export const a = 1;\n")
    _write(tmp_path, "b/tsconfig.json", json.dumps({"include": ["other.ts"]}))
    _write(tmp_path, "b/b.ts", "export const b = 1;\n")
    _write(tmp_path, "b/other.ts", "export const o = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", ["a/a.ts", "b/b.ts"], declares=True),
            _entry("a/tsconfig.json", ["a/a.ts"], declares=True),
            _entry("b/tsconfig.json", ["b/other.ts"], declares=True),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["a", "."]
    records = write_plan(tmp_path, ["a", "."], ["a", "."])
    generated = [record[1] for record in records if record[0] == "config"]
    assert len(generated) == 1
    config = json.loads(Path(generated[0]).read_text())
    assert config["files"] == ["b/b.ts"]
    for path in generated:
        Path(path).unlink()


def test_benign_diagnostics_do_not_block_umbrella_expansion(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """`No inputs were found in config file` is a benign diagnostic: root and
    nested solution configs still expand, and the walk does not index them."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages"}]}),
    )
    _write(
        tmp_path,
        "packages/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "app"}]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _init_repo(tmp_path)
    benign = "No inputs were found in config file 'x'. Specified 'include' paths were '[]'."
    root = _entry("tsconfig.json", [], refs=["packages"])
    root["errors"] = [benign]
    packages = _entry("packages/tsconfig.json", [], refs=["packages/app"])
    packages["errors"] = [benign]
    _stub_oracle(
        monkeypatch,
        [
            root,
            packages,
            _entry("packages/app/tsconfig.json", ["packages/app/src/a.ts"]),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["packages/app"]
    assert expanded_config_paths(tmp_path) == {"packages/tsconfig.json"}
    tree = _MOD.load_tree(tmp_path)
    walked = {
        _MOD._indexer_config(tmp_path, str(root_path))
        for root_path, _has_references in _MOD._walk_references(tmp_path, tree, ".", set())
    }
    assert tmp_path / "tsconfig.json" not in walked
    assert tmp_path / "packages/tsconfig.json" not in walked
    assert tmp_path / "packages/app/tsconfig.json" in walked


def test_a_config_dropping_a_shared_file_pulls_in_the_competing_emitter(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Remove `../shared.ts` from `a`'s files list: `b` still compiles it, so a
    partial rebuild must include `b` to replace the document `a` dropped."""
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts", "../shared.ts"]}))
    _write(tmp_path, "a/local.ts", "export const a = 1;\n")
    _write(tmp_path, "b/tsconfig.json", json.dumps({"files": ["local.ts", "../shared.ts"]}))
    _write(tmp_path, "b/local.ts", "export const b = 1;\n")
    _write(tmp_path, "shared.ts", "export const s = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/local.ts"]),
            _entry("b/tsconfig.json", ["b/local.ts", "shared.ts"]),
        ],
    )
    base = {"files": ["local.ts", "../shared.ts"]}
    assert select_projects_for_delta(
        ["a", "b"],
        ["a/tsconfig.json"],
        {"a/tsconfig.json": base},
        checkout=tmp_path,
    ) == ["a", "b"]


def test_a_config_change_with_an_unknown_old_file_set_rebuilds_every_member(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The BASE file set is not computable (a narrowed include glob): only the
    full member set is safe, as the change may have dropped a shared file."""
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "a/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "b/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "b/src/b.ts", "export const b = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/src/a.ts"]),
            _entry("b/tsconfig.json", ["b/src/b.ts", "shared.ts"]),
        ],
    )
    base = {"include": ["src", "../shared"]}
    assert select_projects_for_delta(
        ["a", "b"],
        ["a/tsconfig.json"],
        {"a/tsconfig.json": base},
        checkout=tmp_path,
    ) == ["a", "b"]


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


def _closure_tree(root: Path) -> list[str]:
    _write(
        root,
        "packages/a/tsconfig.build.json",
        json.dumps({"include": ["src"], "references": [{"path": "../b/tsconfig.build.json"}]}),
    )
    _write(
        root,
        "packages/a/tsconfig.spec.json",
        json.dumps({"include": ["tests"], "references": [{"path": "./tsconfig.build.json"}]}),
    )
    _write(root, "packages/b/tsconfig.build.json", json.dumps({"include": ["src"]}))
    return [
        "packages/a/tsconfig.build.json",
        "packages/a/tsconfig.spec.json",
        "packages/b/tsconfig.build.json",
    ]


def test_plan_runs_each_project_once_for_the_members_that_keep_its_documents(
    tmp_path: Path,
) -> None:
    targets = _closure_tree(tmp_path)
    runs, merge = plan_project_runs(tmp_path, targets)
    assert [(run.target, run.drop_references) for run in runs] == [
        ("packages/a/tsconfig.build.json", True),
        ("packages/a/tsconfig.spec.json", True),
        ("packages/b/tsconfig.build.json", False),
    ]
    a_build, a_spec, b_build = targets
    assert merge == [(0, a_build), (0, a_spec), (1, a_spec), (2, b_build)]


def test_plan_without_references_runs_the_members_as_they_are(tmp_path: Path) -> None:
    for name in ("app", "lib"):
        _write(tmp_path, f"packages/{name}/tsconfig.json", json.dumps({"include": ["src"]}))
    targets = ["packages/app", "packages/lib"]
    assert write_plan(tmp_path, targets) == [
        ("index", "0", "packages/app", "1", "1"),
        ("index", "1", "packages/lib", "1", "1"),
        ("merge", "0", "packages/app"),
        ("merge", "1", "packages/lib"),
    ]
    assert sorted(p.name for p in (tmp_path / "packages/app").iterdir()) == ["tsconfig.json"]


def test_plan_names_the_emitting_project_of_a_walked_reference(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """`mid` is no member; `app` references it. The merge pair follows app's
    walk into mid, so the plan names mid as the run's emitter."""
    _write(
        tmp_path,
        "alpha/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../mid"}]}),
    )
    _write(tmp_path, "zeta/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(
        tmp_path,
        "mid/tsconfig.json",
        json.dumps({"include": ["src", "../shared/**/*.ts"]}),
    )
    _write(tmp_path, "shared/util.ts", "export const u = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry(
                "alpha/tsconfig.json",
                ["alpha/src/a.ts"],
                refs=["mid"],
                declares=True,
            ),
            _entry("zeta/tsconfig.json", ["zeta/src/z.ts"], declares=True),
            _entry("mid/tsconfig.json", ["shared/util.ts"], refs=[], declares=True),
        ],
    )
    tree = _MOD.load_tree(tmp_path)
    runs, _merge = plan_project_runs(tmp_path, ["alpha", "zeta"], ["alpha", "zeta"], tree)
    assert [run.emitter for run in runs] == ["mid", "alpha", "zeta"]
    records = write_plan(tmp_path, ["alpha", "zeta"], ["alpha", "zeta"], tree)
    assert ("emitter", "0", "mid") in records


def test_the_root_member_runs_a_generated_config_listing_only_its_own_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The covered umbrella's own member keeps the files no member covers:
    its run reads a generated config listing exactly those files."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src", "e2e"]}))
    _write(tmp_path, "src/main.ts", "export const m = 1;\n")
    _write(tmp_path, "e2e/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "e2e/test.ts", "export const t = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", ["src/main.ts", "e2e/test.ts"], declares=True),
            _entry("e2e/tsconfig.json", ["e2e/test.ts"]),
        ],
    )
    records = write_plan(tmp_path, ["e2e", "."], ["e2e", "."])
    configs = [record[1] for record in records if record[0] == "config"]
    assert len(configs) == 1
    assert Path(configs[0]).name.startswith(".scip-root.")
    generated = json.loads(Path(configs[0]).read_text())
    assert generated["files"] == ["src/main.ts"]
    assert generated["extends"] == "./tsconfig.json"
    # the pass removes what it wrote: the plan named the file, the caller unlinks it
    for path in configs:
        Path(path).unlink()
    assert _git(tmp_path, "status", "--porcelain", "--ignored") == ""


def test_plan_walks_a_solution_config_without_running_it(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "./tools/tsconfig.build.json"}]}),
    )
    _write(
        tmp_path,
        "packages/app/tools/tsconfig.build.json",
        json.dumps({"include": ["*.ts"]}),
    )
    runs, merge = plan_project_runs(tmp_path, ["packages/app"])
    assert [run.target for run in runs] == [
        str(tmp_path / "packages/app/tools/tsconfig.build.json")
    ]
    assert merge == [(0, "packages/app")]


# ---------------------------------------------------------------------------
# outside documents: the merge's questions, answered by the oracle
# ---------------------------------------------------------------------------


def test_a_member_emits_outside_only_what_its_files_hold(tmp_path: Path, monkeypatch: Any) -> None:
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/*.ts"]}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/d/src/b.ts", "export const b = 1;\n")
    _write(tmp_path, "shared/util.ts", "export const u = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("packages/c/tsconfig.json", ["shared/util.ts"]),
            _entry("packages/d/tsconfig.json", ["packages/d/src/b.ts"]),
        ],
    )
    tree = _MOD.load_tree(tmp_path)
    assert member_emits_outside(tree, tmp_path, "packages/c", "shared/util.ts")
    assert not member_emits_outside(tree, tmp_path, "packages/d", "shared/util.ts")
    # a member directory with no tsconfig reads only its own directory
    (tmp_path / "packages/e").mkdir()
    assert not member_emits_outside(tree, tmp_path, "packages/e", "shared/util.ts")


def test_without_the_oracle_an_outside_file_stays_claimable(tmp_path: Path) -> None:
    tree = _MOD._Tree(configs={}, fallback="no oracle")
    assert member_emits_outside(tree, tmp_path, "packages/c", "shared/util.ts")


def test_has_config_recognises_an_explicit_member_config(tmp_path: Path) -> None:
    _write(tmp_path, "app/build.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "libs/core/tsconfig.json", json.dumps({"include": ["src"]}))
    changed = tmp_path / "changed.txt"
    changed.write_bytes(b"app/build.json\0")
    deleted = tmp_path / "deleted.txt"
    deleted.write_bytes(b"")
    rc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "has-config",
            "--changed-file-list",
            str(changed),
            "--deleted-file-list",
            str(deleted),
            "--",
            "app/build.json",
            "libs/core",
        ],
        capture_output=True,
    ).returncode
    assert rc == 0


# ---------------------------------------------------------------------------
# the node helper, with the real compiler
# ---------------------------------------------------------------------------


def _typescript_dir() -> str | None:
    override = os.environ.get("SCIP_TS_ORACLE_TYPESCRIPT")
    if override and Path(override, "typescript").is_dir():
        return override
    root = Path(__file__).resolve().parents[2]
    for candidate in (
        root / "frontend" / "node_modules",
        root / "sdk" / "typescript" / "node_modules",
        root / "var" / "code-toolchains" / "lib" / "loom-node-tools" / "node_modules",
    ):
        if (candidate / "typescript" / "package.json").is_file():
            return str(candidate)
    return None


def _node_and_typescript() -> str | None:
    if not shutil.which("node"):
        return None
    return _typescript_dir()


def _oracle(checkout: Path, typescript: str | None, *configs: str) -> dict[str, Any]:
    node = shutil.which("node")
    assert node
    argv = [node, str(_ORACLE)]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout), *configs]
    proc = subprocess.run(argv, capture_output=True, check=True)
    return json.loads(proc.stdout)


def test_the_oracle_parses_the_scenarios_with_the_compiler(tmp_path: Path) -> None:
    """The scenario list end to end, through the real TypeScript parser:
    an include-style umbrella, a nested umbrella, extends, and an outDir
    exclude."""
    typescript = _node_and_typescript()
    if typescript is None:
        pytest.skip("node or the typescript package is absent")
    files = {
        "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
        "src/root.ts": "export const r = 1;\n",
        "packages/tsconfig.json": json.dumps({"files": [], "references": [{"path": "app"}]}),
        "packages/app/tsconfig.json": json.dumps(
            {
                "extends": "../base.json",
                "include": ["src"],
                "exclude": ["dist"],
                "compilerOptions": {"outDir": "dist"},
            }
        ),
        "packages/base.json": json.dumps({"compilerOptions": {"strict": True}, "include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/app/dist/gen.ts": "export const g = 1;\n",
    }
    for rel, text in files.items():
        _write(tmp_path, rel, text)
    _init_repo(tmp_path)
    payload = _oracle(
        tmp_path,
        typescript,
        "tsconfig.json",
        "packages/tsconfig.json",
        "packages/app/tsconfig.json",
    )
    assert payload["fallback"] is None
    by_path = {entry["path"]: entry for entry in payload["configs"]}
    # the include-style umbrella reaches the nested umbrella's member through
    # the extends-inherited include, and its outDir files stay out of the program
    assert by_path["tsconfig.json"]["fileNames"] == [
        "src/root.ts",
        "packages/app/dist/gen.ts",
        "packages/app/src/a.ts",
    ]
    assert by_path["packages/tsconfig.json"]["projectReferences"] == ["packages/app"]
    member = by_path["packages/app/tsconfig.json"]
    assert member["fileNames"] == ["packages/app/src/a.ts"]
    assert member["outputs"] == {"outDir": "packages/app/dist"}
    assert "packages/app/dist/gen.ts" not in member["fileNames"]
    # discovery turns the same tree into members, and the filter selects by
    # the compiler's own file sets
    members = discover_umbrella_projects(tmp_path)
    assert members == ["packages/app", "."]
    # the list files stay outside the checkout: the tree must stay clean
    lists = tmp_path.parent
    changed = lists / "changed.txt"
    changed.write_bytes(b"packages/app/src/a.ts\0")
    deleted = lists / "deleted.txt"
    deleted.write_bytes(b"")
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "filter",
            "--changed-file-list",
            str(changed),
            "--deleted-file-list",
            str(deleted),
            "--checkout",
            str(tmp_path),
            "--",
            *members,
        ],
        capture_output=True,
        check=True,
    )
    assert proc.stdout.split(b"\0") == [b"packages/app", b""]
    assert _git(tmp_path, "status", "--porcelain", "--ignored") == ""


def test_the_oracle_parses_jsonc_and_reports_a_config_it_cannot_read(tmp_path: Path) -> None:
    """Comments and trailing commas parse (the compiler's own reader); a
    broken extends yields the compiler's diagnostics and no file set."""
    typescript = _node_and_typescript()
    if typescript is None:
        pytest.skip("node or the typescript package is absent")
    _write(
        tmp_path,
        "tsconfig.json",
        '{\n  // solution root\n  "files": [],\n  "references": [ { "path": "a" }, ],\n}\n',
    )
    _write(tmp_path, "a/tsconfig.json", json.dumps({"extends": "./base.json", "include": ["src"]}))
    _write(tmp_path, "broken.json", "[1, 2]")
    payload = _oracle(tmp_path, typescript, "tsconfig.json", "a/tsconfig.json", "broken.json")
    by_path = {entry["path"]: entry for entry in payload["configs"]}
    assert by_path["tsconfig.json"]["projectReferences"] == ["a"]
    assert by_path["a/tsconfig.json"]["fileNames"] == []
    assert any("base.json" in error for error in by_path["a/tsconfig.json"]["errors"])
    assert by_path["broken.json"]["fileNames"] == []
    assert by_path["broken.json"]["errors"]


def test_the_oracle_reads_the_compiler_from_a_probe_dir_that_lacks_it(tmp_path: Path) -> None:
    """One bad probe directory is not a fallback: a missing typescript there
    still finds the compiler elsewhere, and only a run with no compiler at
    all reports the fallback."""
    if not shutil.which("node"):
        pytest.skip("node is absent")
    typescript = _typescript_dir()
    if typescript is None:
        pytest.skip("the typescript package is absent")
    probe = tmp_path / "nowhere"
    payload = _oracle(tmp_path, str(probe), "tsconfig.json")
    if payload["fallback"] is not None:
        # the compiler lives outside the checkout: the probe dir cannot walk
        # to it, so the environment names it, as the driver does
        os.environ["SCIP_TS_ORACLE_TYPESCRIPT"] = typescript
        payload = _oracle(tmp_path, str(probe), "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"]


def test_a_generated_residual_config_compiles_only_its_residual_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The residual member reads the umbrella's options over only its own
    files: the generated config clears the include inherited through
    `extends`, or tsc compiles the child-covered files in it too."""
    typescript = _node_and_typescript()
    if typescript is None:
        pytest.skip("node or the typescript package is absent")
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "hub"}]}))
    _write(tmp_path, "hub/tsconfig.json", json.dumps({"include": ["child", "residual"]}))
    _write(tmp_path, "hub/child/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "hub/child/a.ts", "export const a = 1;\n")
    _write(tmp_path, "hub/residual/r.ts", "export const r = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["hub"]),
            _entry("hub/tsconfig.json", ["hub/child/a.ts", "hub/residual/r.ts"], declares=True),
            _entry("hub/child/tsconfig.json", ["hub/child/a.ts"], declares=True),
        ],
    )
    members = discover_umbrella_projects(tmp_path)
    assert members == ["hub/child", "hub"]
    records = write_plan(tmp_path, members, members)
    generated = [record[1] for record in records if record[0] == "config"]
    assert len(generated) == 1
    config_path = Path(generated[0])
    config = json.loads(config_path.read_text())
    assert config["files"] == ["residual/r.ts"]
    assert config["include"] == []
    node = shutil.which("node")
    assert node
    proc = subprocess.run(
        [
            node,
            str(Path(typescript, "typescript", "bin", "tsc")),
            "-p",
            str(config_path),
            "--listFilesOnly",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    listed = [
        Path(line).relative_to(tmp_path).as_posix()
        for line in proc.stdout.splitlines()
        if line.startswith(f"{tmp_path}/")
    ]
    # the parsed set is exactly the residual files: no child file leaks in
    assert listed == ["hub/residual/r.ts"]
    config_path.unlink()


# ---------------------------------------------------------------------------
# second review round: residual plans, configDir, allowJs, last owner, manifests
# ---------------------------------------------------------------------------


def test_a_regular_project_with_a_nested_member_keeps_its_reference_walk(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A nested member that compiles none of its parent's files does not make
    the parent a covered umbrella: its reference walk still runs."""
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "pkg"}]}))
    _write(
        tmp_path,
        "pkg/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "ref"}]}),
    )
    _write(tmp_path, "pkg/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "pkg/ref/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "pkg/ref/r.ts", "export const r = 1;\n")
    _write(tmp_path, "pkg/nested/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "pkg/nested/s.ts", "export const s = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", [], refs=["pkg"]),
            _entry("pkg/tsconfig.json", ["pkg/src/a.ts"], refs=["pkg/ref"], declares=True),
            _entry("pkg/ref/tsconfig.json", ["pkg/ref/r.ts"], declares=True),
            _entry("pkg/nested/tsconfig.json", ["pkg/nested/s.ts"], declares=True),
        ],
    )
    tree = _MOD.load_tree(tmp_path)
    runs, merge = plan_project_runs(tmp_path, ["pkg", "pkg/nested"], ["pkg", "pkg/nested"], tree)
    assert any(run.target.endswith("pkg/ref") for run in runs)
    assert all(run.residual_files is None for run in runs)
    assert (next(i for i, run in enumerate(runs) if run.target == "pkg"), "pkg") in merge


def test_root_files_kept_beside_a_root_level_explicit_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The checkout root member and tsconfig.app.json are two resolved configs
    in scope '.', so discovery keeps both."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": ["root.ts"], "references": [{"path": "./tsconfig.app.json"}]}),
    )
    _write(
        tmp_path,
        "tsconfig.app.json",
        json.dumps({"composite": True, "files": ["app.ts"]}),
    )
    _write(tmp_path, "root.ts", "export const r = 1;\n")
    _write(tmp_path, "app.ts", "export const a = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("tsconfig.json", ["root.ts"], refs=["tsconfig.app.json"], declares=True),
            _entry("tsconfig.app.json", ["app.ts"], declares=True),
        ],
    )
    assert discover_umbrella_projects(tmp_path) == ["tsconfig.app.json", "."]
    runs, merge = plan_project_runs(
        tmp_path, ["tsconfig.app.json", "."], ["tsconfig.app.json", "."]
    )
    assert {run.target for run in runs} == {"tsconfig.app.json", "."}
    assert ("tsconfig.app.json" in {member for _run, member in merge}) and (
        "." in {member for _run, member in merge}
    )


def test_a_base_files_entry_with_config_dir_resolves_against_the_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """`${configDir}` in BASE `files` is the config's directory, so dropping
    the shared entry still finds the competing emitter."""
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    _write(tmp_path, "a/local.ts", "export const a = 1;\n")
    _write(
        tmp_path,
        "b/tsconfig.json",
        json.dumps({"files": ["local.ts", "${configDir}/../shared.ts"]}),
    )
    _write(tmp_path, "b/local.ts", "export const b = 1;\n")
    _write(tmp_path, "shared.ts", "export const s = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/local.ts"]),
            _entry("b/tsconfig.json", ["b/local.ts", "shared.ts"]),
        ],
    )
    base = {"files": ["local.ts", "${configDir}/../shared.ts"]}
    assert select_projects_for_delta(
        ["a", "b"], ["a/tsconfig.json"], {"a/tsconfig.json": base}, checkout=tmp_path
    ) == ["a", "b"]


def test_an_allow_js_change_that_drops_a_shared_file_rebuilds_all_members(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Turning allowJs off can shrink a project's parsed set even when
    files/include are unchanged; the competitor must be rebuilt."""
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps(
            {"compilerOptions": {"allowJs": False}, "include": ["local.ts", "../shared.js"]}
        ),
    )
    _write(tmp_path, "a/local.ts", "export const a = 1;\n")
    _write(
        tmp_path,
        "b/tsconfig.json",
        json.dumps({"compilerOptions": {"allowJs": True}, "files": ["local.ts", "../shared.js"]}),
    )
    _write(tmp_path, "b/local.ts", "export const b = 1;\n")
    _write(tmp_path, "shared.js", "module.exports = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/local.ts"]),
            _entry("b/tsconfig.json", ["b/local.ts", "shared.js"]),
        ],
    )
    base = {
        "compilerOptions": {"allowJs": True},
        "include": ["local.ts", "../shared.js"],
    }
    assert select_projects_for_delta(
        ["a", "b"], ["a/tsconfig.json"], {"a/tsconfig.json": base}, checkout=tmp_path
    ) == ["a", "b"]


def test_removing_the_last_owner_of_a_dropped_file_rebuilds_all_members(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A dropped path no other member compiles has no emitter left to retire
    its live rows in a partial pass, so the full set is selected."""
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    _write(tmp_path, "a/local.ts", "export const a = 1;\n")
    _write(tmp_path, "b/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    _write(tmp_path, "b/local.ts", "export const b = 1;\n")
    _write(tmp_path, "shared.ts", "export const s = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/local.ts"]),
            _entry("b/tsconfig.json", ["b/local.ts"]),
        ],
    )
    base = {"files": ["local.ts", "../shared.ts"]}
    assert select_projects_for_delta(
        ["a", "b"], ["a/tsconfig.json"], {"a/tsconfig.json": base}, checkout=tmp_path
    ) == ["a", "b"]


def test_a_manifest_change_includes_competing_emitters(tmp_path: Path, monkeypatch: Any) -> None:
    """A package.json change converts the selected member's whole index, so
    the other emitter of a shared outside file joins the selection."""
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts", "../shared.ts"]}))
    _write(tmp_path, "a/local.ts", "export const a = 1;\n")
    _write(tmp_path, "b/tsconfig.json", json.dumps({"files": ["local.ts", "../shared.ts"]}))
    _write(tmp_path, "b/local.ts", "export const b = 1;\n")
    _write(tmp_path, "b/package.json", json.dumps({"name": "b"}))
    _write(tmp_path, "shared.ts", "export const s = 1;\n")
    _init_repo(tmp_path)
    _stub_oracle(
        monkeypatch,
        [
            _entry("a/tsconfig.json", ["a/local.ts", "shared.ts"]),
            _entry("b/tsconfig.json", ["b/local.ts", "shared.ts"]),
        ],
    )
    assert select_projects_for_delta(["a", "b"], ["b/package.json"], checkout=tmp_path) == [
        "a",
        "b",
    ]
