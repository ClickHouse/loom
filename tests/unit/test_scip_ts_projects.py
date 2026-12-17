"""Umbrella-root discovery and delta project selection for the TypeScript tier."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_ts_projects.py"
_SPEC = importlib.util.spec_from_file_location("scip_ts_projects", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_glob_to_regex = _MOD._glob_to_regex
discover_umbrella_projects = _MOD.discover_umbrella_projects
load_tsconfig = _MOD.load_tsconfig
plan_project_runs = _MOD.plan_project_runs
write_plan = _MOD.write_plan
select_projects_for_delta = _MOD.select_projects_for_delta


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _commit(root: Path) -> None:
    """A commit holding the tree: discovery reads the tracked set, as the
    harness runs over a checkout git can read."""
    import subprocess

    run = lambda *a: subprocess.run(  # noqa: E731
        ["git", "-C", str(root), *a], check=True, capture_output=True, text=True
    )
    run("init", "-q")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")


def _solution_root(references: list[str]) -> str:
    return json.dumps({"files": [], "references": [{"path": p} for p in references]})


def test_solution_style_root_keeps_only_its_references(tmp_path: Path) -> None:
    """`include` means `**/*` only when the root names neither `files` nor
    `include`: a `files: []` root still gets only its references, however far
    its directories reach."""
    _write(tmp_path, "tsconfig.json", _solution_root(["packages/app"]))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == ["packages/app"]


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


def test_discover_expands_umbrella_and_nested_umbrellas(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages/app"}, {"path": "libs"}]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(
        tmp_path,
        "libs/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "core"}, {"path": "util"}]}),
    )
    _write(tmp_path, "libs/core/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "libs/util/tsconfig.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == [
        "packages/app",
        "libs/core",
        "libs/util",
    ]


def test_plain_root_tsconfig_is_not_expanded(tmp_path: Path) -> None:
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src"], "compilerOptions": {}}))
    _write(tmp_path, "src/index.ts", "export {}\n")
    assert discover_umbrella_projects(tmp_path) == []


def test_include_style_root_is_an_umbrella_over_its_tracked_members(tmp_path: Path) -> None:
    """The issue's shape: a root whose `include` reaches directories with
    their own tracked `tsconfig.json` is an umbrella over them."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib", "."]


def test_a_member_dir_reached_only_through_a_nested_include_is_a_member(tmp_path: Path) -> None:
    """`include: ["src"]` is TypeScript's own shorthand for `src/**/*`: it
    reaches the member `src` and every tsconfig directory under it."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/nested/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "src/nested", "."]


def test_an_excluded_member_directory_is_not_a_member(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["packages/**/*"], "exclude": ["packages/legacy/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/legacy/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_tsconfig_the_commit_does_not_track_is_not_a_member(tmp_path: Path) -> None:
    """A stub or a leftover config a killed pass left in the working tree
    adds no member: discovery reads the tracked set, as the harness does."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    _write(tmp_path, "packages/left/tsconfig.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_node_modules_is_never_a_member(tmp_path: Path) -> None:
    """TypeScript's default `exclude` is in effect whenever the root names no
    `exclude` of its own."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*"]}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "node_modules/dep/tsconfig.json", "{}")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_a_bom_prefixed_umbrella_root_is_discovered(tmp_path: Path) -> None:
    """TypeScript reads a file through its byte order mark; `load_tsconfig`
    reads `utf-8-sig`, so a BOM-prefixed umbrella is an umbrella."""
    path = tmp_path / "tsconfig.json"
    path.write_bytes("\ufeff".encode("utf-8") + _solution_root(["packages/a"]).encode("utf-8"))
    _write(tmp_path, "packages/a/tsconfig.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == ["packages/a"]


def test_a_root_that_is_not_valid_json_is_rejected_with_a_word(tmp_path: Path, capsys) -> None:
    """Gap 2: a rejected root names itself and its reason on stderr, and the
    pass still exits 0 — only a crash fails it, and nothing drops to the root
    run without a word."""
    _write(tmp_path, "tsconfig.json", "{ not json ]")
    assert discover_umbrella_projects(tmp_path) == []
    err = capsys.readouterr().err
    assert "root tsconfig is not readable" in err
    assert "tsconfig.json" in err


def test_a_reference_outside_the_checkout_is_rejected_with_a_word(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "tsconfig.json", _solution_root(["../outside", "packages/app"]))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    assert discover_umbrella_projects(tmp_path) == ["packages/app"]
    assert "outside the checkout" in capsys.readouterr().err


def test_a_nested_umbrella_expands_to_its_own_members(tmp_path: Path) -> None:
    """A member that is itself a solution-style config contributes its
    members, not itself."""
    _write(tmp_path, "tsconfig.json", _solution_root(["libs"]))
    _write(tmp_path, "libs/tsconfig.json", _solution_root(["core", "util"]))
    _write(tmp_path, "libs/core/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "libs/util/tsconfig.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == ["libs/core", "libs/util"]


def test_nested_members_need_no_rule_a_file_owns_its_most_specific_member(
    tmp_path: Path,
) -> None:
    """`src` and nine projects below it: discovery lists both, and the merge
    gives a file to the longest scope."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src/**/*"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/deep/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _commit(tmp_path)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["src", "src/deep", "."]
    owns = _MOD.project_owns
    assert owns("src", "src/deep/a.ts") and owns("src/deep", "src/deep/a.ts")
    specificity = _MOD.scope_specificity
    assert specificity("src/deep") > specificity("src")


def test_a_workspace_package_outside_the_includes_is_a_member(tmp_path: Path) -> None:
    """`--pnpm-workspaces` indexes every package `pnpm ls -r` lists today, so
    a package outside the root's `include` would lose its rows without this."""
    _write(tmp_path, "pnpm-workspace.yaml", 'packages:\n  - "packages/*"\n')
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/app/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, "packages/extra/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/extra/package.json", json.dumps({"name": "@x/extra"}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/extra", "."]


def test_a_non_workspace_root_adds_no_package_members(tmp_path: Path) -> None:
    """Without a pnpm or yarn workspace there is no `--pnpm-workspaces` pass
    to keep the rows of: a package outside the `include` stays out."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/app/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, "packages/extra/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/extra/package.json", json.dumps({"name": "@x/extra"}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_root_with_files_of_its_own_becomes_a_member_scoped_to_the_root(
    tmp_path: Path,
) -> None:
    """The root's own files (an `extensions/` with a package.json and no
    tsconfig) become one more member, scoped `.`; a `files: []` root has no
    files of its own and joins no member list."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*", "extensions/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]
    assert _MOD.project_scope(".") == "." and _MOD.project_owns(".", "extensions/x/index.ts")
    _write(tmp_path, "tsconfig.json", _solution_root(["packages/app"]))
    assert discover_umbrella_projects(tmp_path) == ["packages/app"]


def test_the_root_member_runs_a_generated_config_that_excludes_the_members(
    tmp_path: Path,
) -> None:
    """The root's own member extends the root (the root's options, no
    references) and adds the member directories to its `exclude`, so the run
    keeps only files no member owns."""
    _write(
        tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"], "exclude": ["dist"]})
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert configs[0].name.startswith(".scip-root.")
    assert json.loads(configs[0].read_text()) == {
        "extends": "./tsconfig.json",
        "exclude": ["dist", "./packages/app"],
    }
    # own=0: its empty is a real empty; exclusive=0: its files are nobody
    # else's to keep, so its failure is the pass's.
    assert ("index", "1", str(configs[0].relative_to(tmp_path)), "0", "0") in records
    assert ("merge", "0", "packages/app") in records and ("merge", "1", ".") in records


def test_delta_keeps_only_projects_that_own_the_changed_files() -> None:
    projects = ["packages/app", "packages/lib", "packages/cli"]
    assert select_projects_for_delta(projects, ["packages/lib/src/a.ts"]) == ["packages/lib"]
    assert select_projects_for_delta(
        projects, ["packages/app/src/a.ts", "packages/cli/bin.ts"]
    ) == [
        "packages/app",
        "packages/cli",
    ]
    # a sibling with a shared prefix must not pull in packages/app
    assert select_projects_for_delta(
        ["packages/app", "packages/app-extra"],
        ["packages/app-extra/src/a.ts"],
    ) == ["packages/app-extra"]


def test_shared_config_or_lockfile_keeps_the_full_set() -> None:
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["package.json"]) == projects
    assert select_projects_for_delta(projects, ["tsconfig.base.json"]) == projects
    assert select_projects_for_delta(projects, ["packages/app/pnpm-lock.yaml"]) == projects
    assert select_projects_for_delta(projects, ["packages/app/package.json"]) == ["packages/app"]


def test_non_typescript_changes_do_not_force_a_full_set() -> None:
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["README.md"]) == []


def test_load_tsconfig_accepts_inline_comments_and_paths_globs(tmp_path: Path) -> None:
    path = tmp_path / "tsconfig.json"
    path.write_text(
        """{
  "files": [], // umbrella root
  "compilerOptions": {
    "paths": { "@/*": ["./src/*"] }
  },
  "references": [
    { "path": "packages/app" }, /* app */
  ],
}
"""
    )
    data = load_tsconfig(path)
    assert data["files"] == []
    assert data["compilerOptions"]["paths"]["@/*"] == ["./src/*"]
    assert data["references"][0]["path"] == "packages/app"


def test_discover_preserves_explicit_tsconfig_file_references(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages/app/tsconfig.build.json"}]}),
    )
    _write(
        tmp_path,
        "packages/app/tsconfig.build.json",
        json.dumps({"include": ["src/index.ts"], "compilerOptions": {"strict": True}}),
    )
    assert discover_umbrella_projects(tmp_path) == ["packages/app/tsconfig.build.json"]


def test_a_typescript_path_no_member_owns_selects_no_member() -> None:
    """The merge keeps a document only from a member that owns it, so no member's
    index can hold an unowned path: indexing every member for it converts nothing."""
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["tools/build.ts"]) == []
    assert select_projects_for_delta(projects, ["tools/build.ts", "README.md"]) == []


def test_an_unowned_path_beside_a_selecting_one_keeps_the_full_set() -> None:
    """The converter reads definition kinds from every member it is given: a narrower
    set would write fewer `calls` edges for the window's owned files than the full set."""
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["packages/app/src/a.ts", "outside.ts"]) == projects
    # an unowned manifest beside it rebuilds every member, as before
    assert select_projects_for_delta(projects, ["tools/build.ts", "tools/package.json"]) == projects
    assert select_projects_for_delta(
        ["packages/app/tsconfig.build.json", "packages/lib"],
        ["packages/app/src/a.ts"],
    ) == ["packages/app/tsconfig.build.json"]


def test_posix_path_keeps_a_hidden_member_directory() -> None:
    posix_path = _MOD.posix_path
    assert posix_path(".storybook") == ".storybook"
    assert posix_path("./.storybook/main.ts") == ".storybook/main.ts"
    assert posix_path("./packages/app") == "packages/app"
    assert posix_path("packages\\app\\src\\a.ts") == "packages/app/src/a.ts"


def test_hidden_member_is_not_confused_with_an_unhidden_sibling() -> None:
    project_owns = _MOD.project_owns
    assert project_owns(".storybook", ".storybook/main.ts")
    assert not project_owns("storybook", ".storybook/main.ts")
    assert not project_owns(".storybook", "storybook/main.ts")
    assert select_projects_for_delta(
        [".storybook", "storybook"],
        [".storybook/main.ts"],
    ) == [".storybook"]
    assert select_projects_for_delta(
        [".storybook", "storybook"],
        ["storybook/src/a.ts"],
    ) == ["storybook"]


def test_member_readme_does_not_select_its_project() -> None:
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["packages/app/README.md"]) == []
    assert select_projects_for_delta(
        projects, ["packages/app/README.md", "packages/lib/src/b.ts"]
    ) == ["packages/lib"]


def test_member_package_json_still_selects_its_project() -> None:
    projects = ["packages/app", "packages/lib"]
    assert select_projects_for_delta(projects, ["packages/app/package.json"]) == ["packages/app"]
    assert select_projects_for_delta(projects, ["packages/app/tsconfig.json"]) == ["packages/app"]


def test_root_level_tsconfig_owns_documents_at_the_checkout_root() -> None:
    """Vite/Angular roots use tsconfig.app.json at the checkout root."""
    assert _MOD.project_scope("tsconfig.app.json") == "."
    assert _MOD.project_scope("packages/app/tsconfig.app.json") == "packages/app"
    owns = _MOD.project_owns
    assert owns("tsconfig.app.json", "src/main.ts")
    assert owns("tsconfig.app.json", "main.ts")
    # Root scope covers nested paths too; merge prefers a longer member scope.
    assert owns("tsconfig.app.json", "packages/app/src/a.ts")
    assert owns("packages/app/tsconfig.app.json", "packages/app/src/a.ts")
    assert not owns("packages/app/tsconfig.app.json", "src/main.ts")


def test_delta_selects_a_root_tsconfig_for_a_root_source_change() -> None:
    projects = ["tsconfig.app.json", "packages/lib"]
    assert select_projects_for_delta(projects, ["src/main.ts"]) == ["tsconfig.app.json"]
    # The root tsconfig also owns packages/lib; merge prefers the longer scope.
    assert select_projects_for_delta(projects, ["packages/lib/src/b.ts"]) == [
        "tsconfig.app.json",
        "packages/lib",
    ]


def test_filter_drops_names_that_are_not_utf8_and_prints_members_verbatim(
    tmp_path: Path,
) -> None:
    """A window name that is not UTF-8 is dropped with the converter's warning: no tier
    holds a row under one, so it selects no member. A member path is printed back byte
    for byte, one whose name is not UTF-8 too."""
    changed = tmp_path / "changed.txt"
    # A UTF-8 locale other than C gives stdout the strict error handler;
    # pin it so the test does not depend on the host's locale.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8:strict"}
    env.pop("PYTHONUTF8", None)

    def run(cmd: bytes, *members: bytes) -> subprocess.CompletedProcess[bytes]:
        argv = [sys.executable, os.fsencode(_SCRIPT), cmd, b"--changed-file-list"]
        return subprocess.run([*argv, os.fsencode(changed), *members], env=env, capture_output=True)

    changed.write_bytes(b"packages/caf\xe9/src/a.ts\0packages/lib/caf\xe9.md\0")
    out = run(b"filter", b"--", b"packages/caf\xe9", b"packages/lib")
    assert out.returncode == 0, out.stderr
    assert out.stdout == b""
    assert out.stderr.count(b"warning: skipping a path that is not UTF-8") == 2
    changed.write_bytes(b"caf\xe9.md\0package.json\0")
    # NUL-terminated: a member name may hold any byte but NUL, a newline included.
    out = run(b"filter", b"--", b"packages/caf\xe9", b"packages/lib")
    assert out.stdout == b"packages/caf\xe9\0packages/lib\0"
    for cmd in (b"has-config", b"has-shared"):
        rc = run(cmd)
        assert rc.returncode == 0, rc.stderr


def test_a_member_named_with_a_byte_that_is_not_utf8_owns_no_valid_name() -> None:
    """`packages/caf\ufffd` is a valid directory, and `replace` decoding spells the member
    `packages/caf<0xe9>` the same way: a change under the first selects the first only."""
    odd = os.fsdecode(b"packages/caf\xe9")
    twin = "packages/caf\ufffd"
    assert select_projects_for_delta([odd, twin], [f"{twin}/src/a.ts"]) == [twin]


def _closure_tree(root: Path) -> list[str]:
    """Two packages as typescript-eslint lays them out: build and spec configs
    named by the umbrella, each build config referencing its dependencies'."""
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
    """One process per member indexed b three times and a's build config twice.
    The plan runs each once, in the per-member order; b's files lie in
    packages/b, which a's members do not own, so b runs for itself only."""
    targets = _closure_tree(tmp_path)
    runs, merge = plan_project_runs(tmp_path, targets)
    assert [(run.target, run.drop_references) for run in runs] == [
        ("packages/a/tsconfig.build.json", True),
        ("packages/a/tsconfig.spec.json", True),
        ("packages/b/tsconfig.build.json", False),
    ]
    a_build, a_spec, b_build = targets
    assert merge == [(0, a_build), (0, a_spec), (1, a_spec), (2, b_build)]


def test_plan_skips_package_references_of_a_root_level_member(tmp_path: Path) -> None:
    """A delta selects a root-level member with a package beside it. The package
    member owns everything under packages/a, so the root member's reference
    to it does not run, while a root-level config it references does."""
    targets = _closure_tree(tmp_path)
    _write(
        tmp_path,
        "tsconfig.repo.json",
        json.dumps(
            {
                "include": ["*.ts"],
                "references": [
                    {"path": "./packages/a/tsconfig.build.json"},
                    {"path": "./tsconfig.spec.json"},
                ],
            }
        ),
    )
    _write(tmp_path, "tsconfig.spec.json", json.dumps({"include": ["vitest.config.mts"]}))
    known = [*targets, "tsconfig.repo.json"]
    runs, merge = plan_project_runs(tmp_path, ["tsconfig.repo.json"], known)
    assert [(run.target, run.drop_references) for run in runs] == [
        (str(tmp_path / "tsconfig.spec.json"), False),
        ("tsconfig.repo.json", True),
    ]
    assert merge == [(0, "tsconfig.repo.json"), (1, "tsconfig.repo.json")]


def test_plan_keeps_a_reference_whose_files_may_leave_its_directory(tmp_path: Path) -> None:
    """An `include` outside the project, or an `extends` the helper cannot
    find, may put documents under the member: that reference still runs."""
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../lib"}, {"path": "../util"}]}),
    )
    _write(
        tmp_path,
        "packages/lib/tsconfig.json",
        json.dumps({"include": ["src", "../app/shared"]}),
    )
    _write(
        tmp_path,
        "packages/util/tsconfig.json",
        json.dumps({"extends": "@missing/tsconfig", "include": ["src"]}),
    )
    known = ["packages/app", "packages/lib", "packages/util"]
    runs, merge = plan_project_runs(tmp_path, ["packages/app"], known)
    assert [(run.target, run.drop_references) for run in runs] == [
        (str(tmp_path / "packages/lib"), False),
        (str(tmp_path / "packages/util"), False),
        ("packages/app", True),
    ]
    assert merge == [(0, "packages/app"), (1, "packages/app"), (2, "packages/app")]


def test_plan_keeps_a_members_run_alone_when_its_tsconfig_references_a_sibling(
    tmp_path: Path,
) -> None:
    """`lib` references `app`, the sibling member the umbrella also names. `lib`'s
    run drops that reference and indexes `lib`'s documents alone, so no other
    member's merge reads it: its failure is `lib`'s, though its empty part is still
    the empty of a run that did not run alone (`own` 0)."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(
        tmp_path,
        "packages/lib/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../app"}]}),
    )
    targets = ["packages/app", "packages/lib"]
    runs, merge = plan_project_runs(tmp_path, targets)
    assert [(run.drop_references, run.own, run.exclusive) for run in runs] == [
        (False, True, True),
        (True, False, True),
    ]
    assert merge == [(0, "packages/app"), (1, "packages/lib")]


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


def test_plan_writes_a_config_that_extends_the_project_without_its_references(
    tmp_path: Path,
) -> None:
    targets = _closure_tree(tmp_path)
    records = write_plan(tmp_path, targets)
    generated = sorted(tmp_path.glob("packages/*/.scip-norefs.*"))
    assert sorted(r for r in records if r[0] == "config") == sorted(
        ("config", str(path)) for path in generated
    )
    build = next(path for path in generated if path.name.endswith(".tsconfig.build.json"))
    assert build.parent == tmp_path / "packages/a"
    assert json.loads(build.read_text()) == {"extends": "./tsconfig.build.json"}
    # `a`'s build config is read by both of `a`'s members' merges, so neither
    # member's failure may take it.
    assert ("index", "0", str(build.relative_to(tmp_path)), "0", "0") in records
    assert len(generated) == 2  # a's build and spec configs; b has no references


def test_a_plan_that_fails_midway_removes_the_configs_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _closure_tree(tmp_path)
    real = _MOD._write_without_references
    calls: list[Path] = []

    def fail_on_the_second(config: Path) -> Path:
        if calls:
            raise OSError("read-only directory")
        calls.append(real(config))
        return calls[0]

    monkeypatch.setattr(_MOD, "_write_without_references", fail_on_the_second)
    with pytest.raises(OSError, match="read-only"):
        write_plan(tmp_path, targets)
    assert len(calls) == 1
    assert list(tmp_path.glob("packages/*/.scip-norefs.*")) == []


def test_a_generated_config_is_removed_when_writing_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _closure_tree(tmp_path)
    real_fdopen = os.fdopen

    class FailingWrite:
        def __init__(self, fd: int) -> None:
            self._file = real_fdopen(fd, "w", encoding="utf-8")

        def __enter__(self) -> FailingWrite:
            return self

        def __exit__(self, *exc: object) -> None:
            self._file.close()

        def write(self, text: str) -> int:
            raise OSError("no space left on device")

    monkeypatch.setattr(_MOD.os, "fdopen", lambda fd, *args, **kwargs: FailingWrite(fd))
    with pytest.raises(OSError, match="no space left"):
        write_plan(tmp_path, targets)
    assert list(tmp_path.glob("packages/*/.scip-norefs.*")) == []


def test_a_generated_config_is_removed_when_it_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _closure_tree(tmp_path)
    opened: list[int] = []
    closed: list[int] = []
    real_close = os.close

    def failing_fdopen(fd: int, *args: object, **kwargs: object) -> None:
        opened.append(fd)
        raise OSError("too many open files")

    def recording_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(_MOD.os, "fdopen", failing_fdopen)
    monkeypatch.setattr(_MOD.os, "close", recording_close)
    with pytest.raises(OSError, match="too many open files"):
        write_plan(tmp_path, targets)
    assert list(tmp_path.glob("packages/*/.scip-norefs.*")) == []
    # mkstemp's descriptor outlives a failed fdopen unless the helper closes it.
    assert opened, "fdopen was never reached"
    assert opened[0] in closed


def test_plan_walks_a_solution_config_without_running_it(tmp_path: Path) -> None:
    """A config with no files of its own is never indexed, but its references are."""
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "./tools"}]}),
    )
    _write(
        tmp_path,
        "packages/app/tools/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "./tsconfig.build.json"}]}),
    )
    _write(tmp_path, "packages/app/tools/tsconfig.build.json", json.dumps({"include": ["*.ts"]}))
    runs, merge = plan_project_runs(tmp_path, ["packages/app"])
    assert [(run.target, run.drop_references) for run in runs] == [
        (str(tmp_path / "packages/app/tools/tsconfig.build.json"), False),
        ("packages/app", True),
    ]
    assert merge == [(0, "packages/app"), (1, "packages/app")]


def test_plan_runs_a_jsconfig_as_it_is(tmp_path: Path) -> None:
    """scip-typescript adds compiler options by the file name jsconfig.json."""
    _write(
        tmp_path,
        "web/jsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../lib"}]}),
    )
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": ["src"]}))
    runs, _ = plan_project_runs(tmp_path, ["web/jsconfig.json", "lib"])
    assert [(run.target, run.drop_references) for run in runs] == [
        ("web/jsconfig.json", False),
        ("lib", False),
    ]


def test_two_explicit_configs_in_one_directory_are_both_members(tmp_path: Path) -> None:
    """An umbrella naming both `tsconfig.build.json` and `tsconfig.spec.json`
    indexes both: merge treats sibling tsconfigs as separate projects, each
    keeping the documents it emits, so discovery keeps each referenced path."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app/tsconfig.build.json"},
                    {"path": "packages/app/tsconfig.spec.json"},
                ],
            }
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.build.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/tsconfig.spec.json", json.dumps({"include": ["test"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == [
        "packages/app/tsconfig.build.json",
        "packages/app/tsconfig.spec.json",
    ]


def test_the_root_member_keeps_typescripts_default_exclude(tmp_path: Path) -> None:
    """A generated root config always sets `exclude`, which TypeScript
    overwrites rather than merges: when the root's chain names none, the
    generated one carries TypeScript's default, or the run indexes
    dependencies."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == [
        "node_modules",
        "bower_components",
        "jspm_packages",
        "./packages/app",
    ]


def test_a_present_empty_exclude_clears_the_inherited_exclusions(
    tmp_path: Path,
) -> None:
    """`exclude: []` is present: TypeScript overwrites `exclude` through
    `extends` rather than merging, so a root that clears the inherited
    exclusions runs with none — and the generated root member adds only
    the member directories, not the base's list."""
    _write(tmp_path, "tsconfig.base.json", json.dumps({"exclude": ["generated"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"extends": "./tsconfig.base.json", "include": ["packages/**/*"], "exclude": []}
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["./packages/app"]


def test_the_last_base_of_an_extends_list_names_the_exclude(
    tmp_path: Path,
) -> None:
    """TypeScript overwrites `exclude` through `extends`, so the LAST base
    of `extends: ["./a.json", "./b.json"]` that names a list wins — a
    first base that names none must not stop the search with
    TypeScript's default, or the generated root member would index what
    the second base excludes."""
    _write(tmp_path, "tsconfig.a.json", json.dumps({}))
    _write(tmp_path, "tsconfig.b.json", json.dumps({"exclude": ["generated"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {
                "extends": ["./tsconfig.a.json", "./tsconfig.b.json"],
                "include": ["packages/**/*"],
            }
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["generated", "./packages/app"]


def test_an_inherited_exclude_is_written_relative_to_the_root(
    tmp_path: Path,
) -> None:
    """A base in `configs/` excludes `../generated`, which TypeScript reads
    against `configs/` — the tree's `generated` directory. The generated
    root member sits beside the root, so the entry must be rewritten
    against the root's own directory, or it excludes a different tree."""
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["../generated"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": "./configs/base.json", "include": ["packages/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["generated", "./packages/app"]


def test_a_present_empty_exclude_clears_a_two_level_extends_chain(
    tmp_path: Path,
) -> None:
    """The clearing is not just of the nearest base: `exclude: []` on the
    root overwrites the whole chain, so neither the base nor the base of
    the base contributes an entry, and no default leaks in."""
    _write(tmp_path, "tsconfig.base2.json", json.dumps({"exclude": ["deep"]}))
    _write(
        tmp_path,
        "tsconfig.base1.json",
        json.dumps({"extends": "./tsconfig.base2.json", "exclude": ["mid"]}),
    )
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"extends": "./tsconfig.base1.json", "include": ["packages/**/*"], "exclude": []}
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["./packages/app"]


def test_a_present_empty_exclude_clears_the_default_exclusions(
    tmp_path: Path,
) -> None:
    """With no chain to inherit, a present `exclude: []` still names the
    exclude: TypeScript's default applies only when the chain names none,
    so the generated root member runs without node_modules."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"], "exclude": []}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["./packages/app"]


def _count_shared(root: Path, config: Path) -> str:
    """The walk's members with `config` expanded exactly once: wrap
    `_discover` and fail the test if the config is ever expanded a second
    real time — a re-entry returns empty from the seen guard, an expansion
    returns its members again. Returns the expected member list."""
    real = _MOD._discover
    expanded: list[list[str]] = []

    def counting(checkout, tsconfig, data, tracked=None, seen=None):
        out = real(checkout, tsconfig, data, tracked, seen)
        if Path(tsconfig).resolve() == config:
            expanded.append(out)
        return out

    _MOD._discover = counting
    try:
        projects = discover_umbrella_projects(root)
    finally:
        _MOD._discover = real
    assert expanded.count(["p"]) == 1, expanded
    return projects


def test_an_excluded_only_source_drops_a_member_a_config_cannot_keep(
    tmp_path: Path,
) -> None:
    """The root's `exclude: ["src/**/*.ts"]` removes the member's only
    source from the root's program; the unexcluded `src/tsconfig.json` is
    no file of that program — TypeScript never indexes a config as a
    source — so the member drops and only the root's own `main.ts` runs."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*"], "exclude": ["src/**/*.ts"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "main.ts", "export const m = 1;\n")
    _write(tmp_path, "src/index.ts", "export const i = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == []


def test_an_exclude_of_only_the_config_leaves_the_member_on_its_source(
    tmp_path: Path,
) -> None:
    """The mirror of the R7 defect: `exclude: ["**/tsconfig.json"]` removes
    the member's config from the root's program, not its source — the
    member survives through the unexcluded source file, and the root keeps
    its own files."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*"], "exclude": ["**/tsconfig.json"]}),
    )
    _write(tmp_path, "main.ts", "export const m = 1;\n")
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/index.ts", "export const i = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "."]


def test_a_shared_base_last_in_a_diamond_extends_names_the_exclude(
    tmp_path: Path,
) -> None:
    """`tsconfig` extends [a, b]; a extends `shared/c`; b extends
    [shared/d, shared/c]; c excludes `../generated`, d excludes
    `../other`. TypeScript reads the LAST base naming an exclude, and
    here that is `c` through `b` — a base already walked on the other
    branch is a diamond, not a cycle: its exclusion must still win.
    Reversing b's list must flip the answer, so the order is
    load-bearing."""
    for last_is_c, expected in ((True, "generated"), (False, "other")):
        order = (
            ["./shared/d.json", "./shared/c.json"]
            if last_is_c
            else ["./shared/c.json", "./shared/d.json"]
        )
        root = tmp_path / ("c-last" if last_is_c else "d-last")
        _write(
            root,
            "tsconfig.json",
            json.dumps({"extends": ["./a.json", "./b.json"], "include": ["packages/**/*"]}),
        )
        _write(root, "a.json", json.dumps({"extends": "./shared/c.json"}))
        _write(root, "b.json", json.dumps({"extends": order}))
        _write(root, "shared/c.json", json.dumps({"exclude": ["../generated"]}))
        _write(root, "shared/d.json", json.dumps({"exclude": ["../other"]}))
        _write(root, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
        records = write_plan(root, ["packages/app", "."], ["packages/app", "."])
        configs = [Path(r[1]) for r in records if r[0] == "config"]
        assert len(configs) == 1
        assert json.loads(configs[0].read_text())["exclude"] == [
            expected,
            "./packages/app",
        ], order


def test_a_wildcard_include_never_descends_into_dot_or_node_modules_dirs(
    tmp_path: Path,
) -> None:
    """TypeScript resolves any wildcard `include` — not only the bare
    `**/*` — without descending into a dot-prefixed or node_modules
    directory: `packages/**/*` indexes `packages/app/p.ts` but not the
    member under `packages/app/.ph` or `packages/app/node_modules/nest`,
    and `**/*.ts` skips `.hidden` (tsc 5.9.3 --listFilesOnly)."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "packages/app/p.ts", "export const p = 1;\n")
    _write(tmp_path, "packages/app/.ph/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "packages/app/.ph/p.ts", "export const p = 1;\n")
    _write(
        tmp_path,
        "packages/app/node_modules/nest/tsconfig.json",
        json.dumps({"include": ["*.ts"]}),
    )
    _write(tmp_path, "packages/app/node_modules/nest/p.ts", "export const p = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*.ts"]}))
    _write(tmp_path, ".hidden/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, ".hidden/p.ts", "export const p = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_single_star_include_segment_never_names_node_modules(
    tmp_path: Path,
) -> None:
    """TypeScript replaces every wildcard in an include with a matcher that
    never names `node_modules`, at any segment position:
    `include: ["packages/*/**/*.ts"]` reaches `packages/app/a.ts` and
    `packages/xy/x.ts` but not the member `packages/node_modules` the `*`
    would otherwise span (tsc 5.9.3 lists only the two sources)."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/*/**/*.ts"]}))
    for name in ("app", "xy", "node_modules"):
        _write(tmp_path, f"packages/{name}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, f"packages/{name}/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/xy", "."]


def test_a_wildcard_include_never_names_a_direct_node_modules_member(
    tmp_path: Path,
) -> None:
    """The same rule at the include's trailing wildcard: `packages/**/*`
    spans `packages/app/` but its final `*` never names `node_modules`, so
    the member whose tsconfig sits directly in it is not selected (tsc
    5.9.3 lists only `packages/app/a.ts`)."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "packages/app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/app/node_modules/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "packages/app/node_modules/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_an_include_naming_node_modules_reaches_through_it() -> None:
    """TypeScript guards the WILDCARD, not the path: an include that names
    `node_modules` explicitly (`node_modules/pkg/**/*.ts`) still indexes
    the file below it (tsc 5.9.3 lists `node_modules/pkg/a.ts`). A guard
    test, green before and after the R8 fix."""
    matchers = _MOD._matchers({"include": ["node_modules/pkg/**/*.ts"]}, "include")
    assert _MOD._reaches(matchers, "node_modules/pkg", ["node_modules/pkg/a.ts"])


def test_a_bare_config_dir_include_names_the_config_directory(
    tmp_path: Path,
) -> None:
    """TypeScript substitutes the `${configDir}` template even when it
    stands alone, and reads the bare directory as a subtree: the member
    `src` is a member and its file is in the root's program (tsc 5.9.3
    lists `src/a.ts`), as the literal `["src"]` include already reads."""
    for include in ("${configDir}", "${configDir}/src"):
        _write(tmp_path, "tsconfig.json", json.dumps({"include": [include]}))
        _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, "src/a.ts", "export const a = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["src", "."], include


def test_an_include_wildcard_never_reaches_a_final_node_modules_directory(
    tmp_path: Path,
) -> None:
    """TypeScript's wildcard stops at any directory named `node_modules`,
    however deep and including the last: the member `x/node_modules` is
    not selected under `include: ["**/*"]`, and neither is a root
    `node_modules` member when a cleared `exclude: []` removed the named
    default entries (tsc 5.9.3 lists only `app/p.ts`)."""
    for cfg, member in (
        ({"include": ["**/*"]}, "x/node_modules"),
        ({"include": ["**/*"], "exclude": []}, "node_modules"),
    ):
        _write(tmp_path, "tsconfig.json", json.dumps(cfg))
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, "app/p.ts", "export const p = 1;\n")
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, f"{member}/p.ts", "export const p = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["app", "."], cfg


def test_a_wrong_case_config_dir_template_is_a_literal_path(tmp_path: Path) -> None:
    """TypeScript substitutes the `${configDir}` template in exactly that
    case: an exclude naming `${CONFIGDIR}/gen` (or `${configdir}/gen`)
    names a literal path that is not there, so the member `gen` stays a
    member and its file is in the program (tsc 5.9.3 lists `gen/a.ts`)."""
    for entry in ("${CONFIGDIR}/gen", "${configdir}/gen"):
        _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*"], "exclude": [entry]}))
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, "app/p.ts", "export const p = 1;\n")
        _write(tmp_path, "gen/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, "gen/a.ts", "export const a = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["app", "gen", "."], entry


def test_an_exclude_glob_matching_an_ancestor_directory_prunes_its_subtree(
    tmp_path: Path,
) -> None:
    """`exclude: ["${configDir}/**/x"]` names the directory `a/x`, and
    TypeScript prunes everything under a directory an exclude matches:
    the member `a/x/deep` under it is not a member, whatever files it
    holds — the pattern matches none of them by name."""
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["${configDir}/**/x"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": "./configs/base.json", "include": ["**/*"]}),
    )
    _write(tmp_path, "main.ts", "export const m = 1;\n")
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/a.ts", "export const a = 1;\n")
    _write(tmp_path, "a/x/deep/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "a/x/deep/d.ts", "export const d = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["other", "."]


def test_an_inherited_glob_exclude_prunes_a_matching_ancestor(tmp_path: Path) -> None:
    """The same pruning through an inherited entry: `configs/base.json`
    excluding `../gen*` matches the root's `generated` directory, so the
    member `generated/nested` beneath it drops, while the untouched
    sibling stays."""
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["../gen*"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": "./configs/base.json", "include": ["**/*"]}),
    )
    _write(tmp_path, "main.ts", "export const m = 1;\n")
    _write(tmp_path, "generated/nested/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "generated/nested/a.ts", "export const a = 1;\n")
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["other", "."]


def test_a_wildcard_exclude_skips_a_hidden_directory(tmp_path: Path) -> None:
    """TypeScript's wildcard never descends into a dot-prefixed directory
    the pattern does not name: `include: ["**/*"]` leaves `.hidden` out,
    while an entry that names it — as a wildcard, since TypeScript reads
    a bare directory name as a file and reports TS18003 — reaches it."""
    for include, expected in ((["**/*"], ["app", "."]), ([".hidden/*"], [".hidden", "."])):
        _write(tmp_path, "tsconfig.json", json.dumps({"include": include}))
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, "app/a.ts", "export const a = 1;\n")
        _write(tmp_path, ".hidden/tsconfig.json", json.dumps({"include": ["*.ts"]}))
        _write(tmp_path, ".hidden/a.ts", "export const a = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == expected, include


def test_a_cleared_exclude_keeps_wildcard_default_directories_out(tmp_path: Path) -> None:
    """`exclude: []` clears the inherited exclusions, yet TypeScript's
    wildcard still never descends into `node_modules`: the member below
    it is not selected by `include: ["**/*"]`."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*"], "exclude": []}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "node_modules/dep/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "node_modules/dep/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_an_empty_exclude_entry_is_ignored(tmp_path: Path) -> None:
    """`exclude: [""]` names no path: TypeScript ignores the empty entry,
    so it must not compile to the whole tree and drop every member."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*"], "exclude": [""]}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_an_inherited_config_dir_exclude_keeps_its_template(tmp_path: Path) -> None:
    """A base in `configs/` excludes `${configDir}/generated`: TypeScript
    substitutes the template with the compiling config's directory, so the
    entry means the tree's `generated` wherever the chain is flattened —
    joining it with the base's directory would exclude
    `configs/generated` beside the root instead."""
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["${configDir}/generated"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": "./configs/base.json", "include": ["packages/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == [
        "${configDir}/generated",
        "./packages/app",
    ]


def test_an_inherited_exclude_drops_a_member_during_discovery(tmp_path: Path) -> None:
    """The root includes `**/*` and extends `configs/base.json`, which
    excludes `../pkg`: TypeScript's program omits `pkg/a.ts`, so discovery
    must not select `pkg` and run the excluded member separately — the
    exclusion set it tests is the chain's, as when writing the root
    config. With the only member excluded, the root runs as itself."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*"], "extends": "./configs/base.json"}),
    )
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["../pkg"]}))
    _write(tmp_path, "main.ts", "export const m = 1;\n")
    _write(tmp_path, "pkg/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "pkg/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == []


def test_the_same_base_named_twice_in_one_extends_list(tmp_path: Path) -> None:
    """`extends: ["./c.json", "./n.json", "./c.json"]` names `c` first and
    last: the middle base that names none must not stop the search, and
    the re-listed base is a diamond, not a cycle — its exclusion counts
    in the last position it holds."""
    _write(tmp_path, "c.json", json.dumps({"exclude": ["gen"]}))
    _write(tmp_path, "n.json", json.dumps({}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": ["./c.json", "./n.json", "./c.json"], "include": ["packages/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["gen", "./packages/app"]


def test_an_extends_cycle_between_bases_terminates(tmp_path: Path) -> None:
    """a extends b and b extends a, neither naming an exclude: the walk
    ends at the config already on the stack, and the chain that names
    none still gets TypeScript's default in the generated root member."""
    _write(tmp_path, "a.json", json.dumps({"extends": "./b.json"}))
    _write(tmp_path, "b.json", json.dumps({"extends": "./a.json"}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": ["./a.json", "./b.json"], "include": ["packages/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == [
        "node_modules",
        "bower_components",
        "jspm_packages",
        "./packages/app",
    ]


def test_a_nested_extends_chain_rewrites_at_every_level(tmp_path: Path) -> None:
    """`tsconfig.json` extends `configs/mid.json` which extends
    `configs/base.json` naming `../generated`: the entry is rewritten
    against each file that runs it, so two levels up it still names the
    tree's `generated`, not `configs/generated` or one further out."""
    _write(tmp_path, "configs/base.json", json.dumps({"exclude": ["../generated"]}))
    _write(tmp_path, "configs/mid.json", json.dumps({"extends": "./base.json"}))
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "./configs/mid.json"}))
    records = write_plan(tmp_path, ["."], ["."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert len(configs) == 1
    assert json.loads(configs[0].read_text())["exclude"] == ["generated"]


def test_a_config_only_member_survives_a_directory_name_include(
    tmp_path: Path,
) -> None:
    """The other side: a member that holds no source file at all survives
    an include that names its directory through its config — TypeScript
    expands `packages/*` to the subtree, and the discovery rule admits a
    reached member whatever it holds; only an excluded SOURCE drops one."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"files": []}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_shared_solution_member_expands_once(tmp_path: Path) -> None:
    """Two members reference one solution config: the expander this replaced
    kept each config seen for the rest of the walk, so it expands once —
    a cycle hit must not drop an in-progress config from the walk."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "app"}, {"path": "lib"}]}),
    )
    for name in ("app", "lib"):
        _write(
            tmp_path,
            f"{name}/tsconfig.json",
            json.dumps({"files": [], "references": [{"path": "../shared"}]}),
        )
    _write(
        tmp_path,
        "shared/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../p"}]}),
    )
    _write(tmp_path, "p/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    shared = (tmp_path / "shared" / "tsconfig.json").resolve()
    assert _count_shared(tmp_path, shared) == ["p"]


def test_a_sibling_reference_does_not_re_enter_an_expanding_config(tmp_path: Path) -> None:
    """A sibling's reference leads back to a config still being expanded:
    the cycle hit ends that expansion, and the config stays recognised for
    the rest of the walk — the second sibling must not expand it again."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "x"}, {"path": "y"}]}),
    )
    _write(
        tmp_path,
        "x/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../y"}]}),
    )
    _write(
        tmp_path,
        "y/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../x"}, {"path": "../p"}]}),
    )
    _write(tmp_path, "p/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    y = (tmp_path / "y" / "tsconfig.json").resolve()
    assert _count_shared(tmp_path, y) == ["p"]


def test_an_extends_inherited_exclude_survives_the_generated_root(
    tmp_path: Path,
) -> None:
    """A root that inherits its `exclude` through `extends` runs with it; the
    generated root member adds the members to that list, not to an empty
    one."""
    _write(tmp_path, "tsconfig.base.json", json.dumps({"exclude": ["generated"]}))
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"extends": "./tsconfig.base.json", "include": ["packages/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    records = write_plan(tmp_path, ["packages/app", "."], ["packages/app", "."])
    configs = [Path(r[1]) for r in records if r[0] == "config"]
    assert json.loads(configs[0].read_text())["exclude"] == ["generated", "./packages/app"]


def test_an_extension_include_glob_reaches_members(tmp_path: Path) -> None:
    """`include: ["**/*.ts"]` reaches a member directory through the files
    under it: the pattern matches no directory name, so a tracked source
    file under the member is what TypeScript (and this match) tests."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*.ts", "**/*.tsx"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/index.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_dot_slash_include_prefix_reaches_members(tmp_path: Path) -> None:
    """TypeScript reads `./src` as `src`, and member paths are normalized
    without the prefix: a root writing `include: ["./packages"]` reaches
    those directories."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["./packages/**/*"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_circular_reference_chain_expands_once(tmp_path: Path) -> None:
    """A solution-style member whose references lead back to an umbrella
    already on the stack is skipped, as the expander this replaced did: the
    expansion terminates."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages/app"}]}),
    )
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../lib"}]}),
    )
    _write(
        tmp_path,
        "packages/lib/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../app"}]}),
    )
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == []


def test_a_single_star_include_keeps_its_depth(tmp_path: Path) -> None:
    """`src/*.ts` names the files of one directory, not the tree below it:
    TypeScript's `*` never crosses a `/`, so only `src` is a member —
    completing the entry to `**/*` would let one star span directories."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src/*.ts"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/deeper/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/index.ts", "export const a = 1;\n")
    _write(tmp_path, "src/deeper/index.ts", "export const b = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "."]


def test_a_literal_file_include_reaches_its_directory(tmp_path: Path) -> None:
    """`include: ["src/index.ts"]` names one file, and TypeScript reaches
    the directory `src` through the file it holds: the match is against the
    tracked paths, not a synthetic name the pattern cannot see."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src/index.ts"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/index.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "."]


def test_a_filename_prefix_include_reaches_its_directory(tmp_path: Path) -> None:
    """`include: ["src/index*.ts"]` constrains the filename and the
    extension; the member is still reached through the file that matches."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src/index*.ts"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/index.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "."]


def test_a_js_exclude_on_a_typescript_only_tree_drops_no_members(
    tmp_path: Path,
) -> None:
    """`exclude: ["**/*.js"]` on a tree of TypeScript sources matches no
    file, so it excludes no member: the probe is the tracked files, and a
    synthetic probe file would drop every member on such a tree."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*.ts"], "exclude": ["**/*.js"]}),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "lib/src/b.ts", "export const b = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "lib", "."]


def test_an_extension_exclude_drops_only_directories_holding_that_extension(
    tmp_path: Path,
) -> None:
    """`exclude: ["**/*.js"]` does drop a member that actually holds a
    `.js` file — TypeScript excludes the directory through its files — and
    leaves a TypeScript-only member in the list."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*.ts"], "exclude": ["**/*.js"]}),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "legacy/tsconfig.json", json.dumps({"include": ["index.js"]}))
    _write(tmp_path, "legacy/index.js", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_a_double_star_without_a_slash_spans_directories(tmp_path: Path) -> None:
    """A trailing `**` (no slash) spans any number of directories, so
    `src**` reaches `src` and every tsconfig directory below it."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src**"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/deep/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/deep/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["src", "src/deep", "."]


def test_a_middle_double_star_reaches_a_literal_filename(tmp_path: Path) -> None:
    """`packages/**/index.ts` spans directories and still constrains the
    filename: the member is reached through the file TypeScript picks, and
    `**/` spans zero directories too, so a file directly in `packages`
    counts as well — and a pattern naming a file that is not there reaches
    no member."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/index.ts"]}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["index.ts"]}))
    _write(tmp_path, "packages/app/index.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/**/other.ts"]}))
    assert discover_umbrella_projects(tmp_path) == []


def test_an_exclude_of_test_files_keeps_the_member_that_holds_sources(
    tmp_path: Path,
) -> None:
    """`exclude: ["**/*.test.ts"]` removes the test file from the root's
    program, not the member that also holds a source file: TypeScript
    excludes files, and a member survives while one file under it is still
    included."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["packages/**/*"], "exclude": ["**/*.test.ts"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/app/src/a.test.ts", "test('a', () => {});\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_a_js_exclude_keeps_a_member_that_holds_typescript_sources(
    tmp_path: Path,
) -> None:
    """A mixed JS/TS tree is normal: `exclude: ["**/*.js"]` drops the `.js`
    files from the root's program, and the member that also holds `.ts`
    sources is still a member."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*"], "exclude": ["**/*.js"]}),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "app/src/helper.js", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_a_default_include_with_a_spec_exclude_keeps_the_member(
    tmp_path: Path,
) -> None:
    """TypeScript's default `include: ["**/*"]` with a `**/*.spec.ts`
    exclude: the spec file leaves the program, the member stays."""
    _write(tmp_path, "tsconfig.json", json.dumps({"exclude": ["**/*.spec.ts"]}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "app/src/a.spec.ts", "test('a', () => {});\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_an_exclude_of_every_member_file_drops_the_member(tmp_path: Path) -> None:
    """The other side: when every file include reaches in a member is
    excluded, no file of the root's program is left there and the member
    drops out — the exclusion is per file, not ignored."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {
                "include": ["packages/**/*"],
                "exclude": ["packages/app/**/*", "generated/**/*"],
            }
        ),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/lib", "."]


def test_a_directory_name_include_glob_selects_its_members(tmp_path: Path) -> None:
    """`include: ["packages/*"]` names the member directories themselves,
    not the files under them: the member is reached through its own name,
    and an exclude that names files (`**/*.test.ts`) removes those files
    from the program without dropping the member — and with no exclude at
    all the member is a member whatever files it holds."""
    for exclude in (["**/*.test.ts"], ["**/*.js"]):
        _write(
            tmp_path,
            "tsconfig.json",
            json.dumps({"include": ["packages/*"], "exclude": exclude}),
        )
        _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
        _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
        _write(tmp_path, "packages/app/src/a.test.ts", "test('a', () => {});\n")
        _write(tmp_path, "packages/app/src/helper.js", "export const a = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["packages/app", "."], exclude
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/*"]}))
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "."]


def test_an_exclude_of_a_directory_name_include_glob_member_drops_only_it(
    tmp_path: Path,
) -> None:
    """`include: ["packages/*"]` with `exclude: ["packages/app/**/*"]`:
    every file the member holds is excluded, so it holds no file of the
    program and drops; the member with a surviving file stays."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["packages/*"], "exclude": ["packages/app/**/*"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/lib", "."]


def test_a_dot_include_names_the_whole_subtree(tmp_path: Path) -> None:
    """`include: ["."]` and `["./"]` name the config's own directory, and
    a bare entry names a whole subtree: every tracked tsconfig directory
    below the root is a member, as with `include: ["src"]` for `src`."""
    for entry in (".", "./"):
        _write(tmp_path, "tsconfig.json", json.dumps({"include": [entry]}))
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
        _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
        _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": ["src"]}))
        _write(tmp_path, "lib/src/b.ts", "export const b = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["app", "lib", "."], entry


def test_an_exclude_of_a_subdirectory_keeps_the_file_outside_it(
    tmp_path: Path,
) -> None:
    """`exclude: ["packages/app/*/"]` (a trailing-slash glob naming the
    member's subdirectory) removes the files under that subdirectory from
    the root's program; the member survives through the file outside it —
    and the member whose every reached file sits under it drops out."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["packages/**/*.ts"], "exclude": ["packages/app/*/"]}),
    )
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/app/index.ts", "export const i = 1;\n")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/lib/src/b.ts", "export const b = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib", "."]
    _write(tmp_path, "packages/app/index.ts", "export const i = 1;\n")
    (tmp_path / "packages/app/index.ts").unlink()
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["packages/lib", "."]


def test_a_trailing_slash_glob_names_a_whole_subtree(tmp_path: Path) -> None:
    """`packages/*/` and `packages/**/` name subtrees, as the matcher's own
    rule says for an entry ending in `/`: a literal trailing slash would
    match no tracked path."""
    for entry in ("packages/*/", "packages/**/"):
        _write(tmp_path, "tsconfig.json", json.dumps({"include": [entry]}))
        _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"include": ["index.ts"]}))
        _write(tmp_path, "packages/app/index.ts", "export const a = 1;\n")
        _commit(tmp_path)
        assert discover_umbrella_projects(tmp_path) == ["packages/app", "."], entry


def test_glob_matching_stays_within_one_directory() -> None:
    """The TypeScript glob semantics the matchers must keep: `*` and `?`
    stop at a `/`, `**/` spans zero or more directories, a bare directory
    entry names a whole subtree, and a suffix constraint survives."""
    assert _glob_to_regex("src/*.ts").match("src/index.ts")
    assert not _glob_to_regex("src/*.ts").match("src/deeper/index.ts")
    assert not _glob_to_regex("src/*.ts").match("src/index.tsx")
    assert _glob_to_regex("src/?.ts").match("src/a.ts")
    assert not _glob_to_regex("src/?.ts").match("src/ab.ts")
    assert _glob_to_regex("packages/").match("packages/app/tsconfig.json")
    assert _glob_to_regex("**/*.ts").match("index.ts")
    assert _glob_to_regex("src/**/*.ts").match("src/index.ts")
    assert _glob_to_regex("src/**/*.ts").match("src/deep/index.ts")
    assert _glob_to_regex("./src/*.ts").match("src/index.ts")
    assert _glob_to_regex("packages/*/").match("packages/app/index.ts")
    assert _glob_to_regex("packages/**/").match("packages/app/index.ts")
    assert _glob_to_regex("packages/*/").match("packages/app/deep/index.ts")


def test_a_literal_file_include_reaches_a_member_outside_a_repository(
    tmp_path: Path,
) -> None:
    """Outside a repository the working tree stands in for the tracked set:
    a literal file include still reaches its member through the file it
    names, as it does inside one."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src/index.ts"]}))
    _write(tmp_path, "src/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "src/index.ts", "export const a = 1;\n")
    assert discover_umbrella_projects(tmp_path) == ["src", "."]


def test_a_js_exclude_on_a_typescript_only_tree_drops_no_members_outside_a_repository(
    tmp_path: Path,
) -> None:
    """The working-tree probe set is real files too: `exclude: ["**/*.js"]`
    on a tree of TypeScript sources matches no file and excludes no member."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["**/*.ts"], "exclude": ["**/*.js"]}),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/src/a.ts", "export const a = 1;\n")
    assert discover_umbrella_projects(tmp_path) == ["app", "."]


def test_an_extension_include_does_not_reach_a_member_without_that_extension(
    tmp_path: Path,
) -> None:
    """`include: ["**/*.ts"]` matches no file under a directory holding only a
    README and its tsconfig, so that directory is not a member: the probe is
    the tracked files, not a synthetic `.ts` name."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["**/*.ts"]}))
    _write(tmp_path, "docs/tsconfig.json", "{}")
    _write(tmp_path, "docs/README.md", "hello\n")
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _commit(tmp_path)
    assert discover_umbrella_projects(tmp_path) == ["app", "."]
