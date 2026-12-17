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
discover_umbrella_projects = _MOD.discover_umbrella_projects
expanded_config_paths = _MOD.expanded_config_paths
is_umbrella_tsconfig = _MOD.is_umbrella_tsconfig
load_tsconfig = _MOD.load_tsconfig
plan_project_runs = _MOD.plan_project_runs
write_plan = _MOD.write_plan
select_projects_for_delta = _MOD.select_projects_for_delta


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_solution_style_root_is_an_umbrella() -> None:
    assert is_umbrella_tsconfig({"files": [], "references": [{"path": "packages/app"}]})
    assert is_umbrella_tsconfig({"files": [], "include": [], "references": [{"path": "a"}]})
    assert not is_umbrella_tsconfig(
        {"files": [], "include": ["src"], "references": [{"path": "a"}]}
    )
    assert not is_umbrella_tsconfig({"compilerOptions": {}, "include": ["src"]})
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


def test_delta_selects_a_member_whose_include_reaches_outside_its_directory(
    tmp_path: Path,
) -> None:
    projects = ["packages/c", "packages/d"]
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/*.ts"]}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/c"
    ]
    assert select_projects_for_delta(
        projects, ["shared/util.ts", "README.md"], checkout=tmp_path
    ) == ["packages/c"]
    assert select_projects_for_delta(projects, ["packages/d/src/a.ts"], checkout=tmp_path) == [
        "packages/d"
    ]
    # A TypeScript path no member can emit still selects no member.
    assert select_projects_for_delta(projects, ["tools/build.ts"], checkout=tmp_path) == []


def test_delta_follows_extends_for_an_outside_include(tmp_path: Path) -> None:
    projects = ["packages/c", "packages/d"]
    _write(
        tmp_path,
        "packages/c/tsconfig.base.json",
        json.dumps({"include": ["src", "../../shared/**/*.ts"]}),
    )
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"extends": "./tsconfig.base.json"}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/c"
    ]


def test_delta_selects_a_member_whose_extends_cannot_be_read(tmp_path: Path) -> None:
    projects = ["packages/c", "packages/d"]
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"extends": "./tsconfig.missing.json", "include": ["src"]}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/c"
    ]
    assert "packages/c" in select_projects_for_delta(
        projects, ["packages/d/src/a.ts"], checkout=tmp_path
    )


def test_delta_selects_a_member_whose_include_glob_is_a_partial_segment(
    tmp_path: Path,
) -> None:
    """`../shared/foo*.ts` compiles `shared/foobar.ts`: the fixed prefix
    `shared/foo` is a file-name prefix, not a directory."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/foo*.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/foobar.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    # the glob also names the exact-prefix file; TypeScript's `*` does not cross
    # `/`, so `shared/foo/bar.ts` is outside the glob, and the prefix stays a
    # file-name prefix rather than the directory `shared/foo`
    assert select_projects_for_delta(projects, ["shared/foo.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/foo/bar.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/other.ts"], checkout=tmp_path) == []


def test_delta_selects_a_member_whose_include_glob_is_a_filename_prefix(
    tmp_path: Path,
) -> None:
    """`../../shared/util*.ts` compiles `shared/util.ts`: the prefix before the
    glob is not a directory, so a directory match misses the member."""
    projects = ["packages/c", "packages/d"]
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/util*.ts"]}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/c"
    ]
    assert select_projects_for_delta(projects, ["shared/utilkit.ts"], checkout=tmp_path) == [
        "packages/c"
    ]
    assert select_projects_for_delta(projects, ["shared/other.ts"], checkout=tmp_path) == []


def test_delta_selects_a_member_whose_include_glob_names_a_sibling_file(
    tmp_path: Path,
) -> None:
    """`../app*.ts` from member `app` compiles the checkout root's
    `app-extra.ts`: the fixed part resolves to the member directory itself,
    so containment is the directory before the globbed component."""
    projects = ["app", "other"]
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src", "../app*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["app-extra.ts"], checkout=tmp_path) == ["app"]
    # the glob names the exact-prefix file too, and a file inside the member's
    # own directory is the member's anyway; a name the glob cannot reach selects none
    assert select_projects_for_delta(projects, ["app.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["app/src/a.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["other-extra.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["other/extra.ts"], checkout=tmp_path) == ["other"]
    # a glob opening a component right after `..`: the fixed part ends in a
    # separator, so the container is already the parent — the entry names the
    # files directly beside the member, one component only
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src", "../*.ts"]}))
    assert select_projects_for_delta(projects, ["root.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["other/x.ts"], checkout=tmp_path) == ["other"]
    # the same rule one level down: `../nest/app*.ts` from `app` reaches the
    # sibling directory `nest`, not the member's own directory
    _write(
        tmp_path,
        "app/tsconfig.json",
        json.dumps({"include": ["src", "../nest/app*.ts"]}),
    )
    assert select_projects_for_delta(projects, ["nest/app-extra.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["nest/other.ts"], checkout=tmp_path) == []


def test_delta_follows_extends_for_an_outside_glob(tmp_path: Path) -> None:
    """A glob in the extended config resolves from that config's directory and
    selects the member for the files it names, not for a sibling directory
    whose name starts with its fixed prefix."""
    projects = ["packages/app", "packages/other"]
    _write(tmp_path, "tsconfig.shared.json", json.dumps({"include": ["shared/foo*.ts"]}))
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"extends": "../../tsconfig.shared.json", "include": ["src"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/foobar.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/foo/bar.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/other.ts"], checkout=tmp_path) == []


def test_delta_matches_include_globs_as_typescript_globs(tmp_path: Path) -> None:
    """`**/` spans zero or more components; `?` is one character; `*` does not
    cross `/` — a change outside the pattern selects no member."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/util.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/b/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/other.ts"], checkout=tmp_path) == []
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/foo?.ts"]}),
    )
    assert select_projects_for_delta(projects, ["shared/foo1.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/foo12.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/foo.ts"], checkout=tmp_path) == []


def test_delta_matches_a_glob_fixed_part_literally(tmp_path: Path) -> None:
    """A member directory name with a regex metacharacter (`.` here) is matched
    literally in the checkout-relative pattern, not as a regex wildcard."""
    projects = ["app.v1", "other"]
    _write(tmp_path, "app.v1/tsconfig.json", json.dumps({"include": ["src", "../app.v1*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["app.v1-extra.ts"], checkout=tmp_path) == ["app.v1"]
    assert select_projects_for_delta(projects, ["appXv1-extra.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["app.v1/src/a.ts"], checkout=tmp_path) == ["app.v1"]


def test_delta_matches_a_trailing_slash_double_star_directory_glob(tmp_path: Path) -> None:
    """`../../shared/**/` is a directory glob: it matches files recursively under
    shared, not a literal trailing `/` that matches nothing."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/b/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["root.ts"], checkout=tmp_path) == []


def test_delta_matches_a_trailing_slash_single_star_directory_glob(tmp_path: Path) -> None:
    """`../../shared/*/` is a directory glob: it names directories, so it owns
    the files under a single-level subdirectory of `shared` at any depth — not
    a literal trailing `/` and not a bare one-component file match."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/*/"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/a/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/b/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    # the star names a directory component, not a file beside the member
    assert select_projects_for_delta(projects, ["shared/x.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["root.ts"], checkout=tmp_path) == []
    # a star and a fixed directory both end in separators: the entry names the
    # directories under every directory the star matches, files under any of them
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/*/src/"]}),
    )
    assert select_projects_for_delta(projects, ["shared/a/src/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/src/d/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/src.ts"], checkout=tmp_path) == []
    # the bare `**` branch spans a newline-containing path as `**/` does
    assert _MOD._entry_matches("shared/a\nb.ts", "shared/**")
    assert _MOD._entry_matches("shared/a\nb/x.ts", "shared/**/*.ts")


def test_delta_matches_an_extensionless_directory_glob_in_both_spellings(
    tmp_path: Path,
) -> None:
    """`../shared/*/src` (no trailing slash, no extension) is a directory glob:
    tsc --showConfig lists `shared/foo/src/a.ts` for it, so the entry must own
    the files under every directory its star matches — as the trailing-slash
    spelling already does."""
    projects = ["app", "other"]
    for entry in ("../shared/*/src", "../shared/*/src/"):
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src", entry]}))
        _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
        assert select_projects_for_delta(projects, ["shared/foo/src/a.ts"], checkout=tmp_path) == [
            "app"
        ], entry
        assert select_projects_for_delta(
            projects, ["shared/foo/src/deep/a.ts"], checkout=tmp_path
        ) == ["app"], entry
        # the last component names a directory, not a file beside the star
        assert (
            select_projects_for_delta(projects, ["shared/foo/src.ts"], checkout=tmp_path) == []
        ), entry
        assert select_projects_for_delta(projects, ["shared/foo.ts"], checkout=tmp_path) == [], (
            entry
        )
        # the failed-member ownership path reads the same entries
        entries = _MOD._outside_entries_for_project(tmp_path, "app")
        assert entries is not None and any(
            _MOD._entry_matches("shared/foo/src/a.ts", e) for e in entries
        ), entry


def test_delta_keeps_a_wildcard_include_tail_a_file_glob(tmp_path: Path) -> None:
    """TypeScript completes an include to a recursive directory glob only when
    its last component is an extensionless, wildcard-free literal
    (`isImplicitGlob` rejects `.`, `*` and `?`): `../shared/*/s*` lists the
    files the star's directory holds that start `s`, and `../shared/*` lists
    the direct children — neither owns files nested under a matched
    directory."""
    projects = ["app", "other"]
    # the star's own directory holds the named files; nothing nested below it
    for entry, hit in (("../shared/*/s*", "shared/foo/src.ts"), ("../shared/*", "shared/foo.ts")):
        _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src", entry]}))
        _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
        assert select_projects_for_delta(projects, [hit], checkout=tmp_path) == ["app"], entry
        assert (
            select_projects_for_delta(projects, ["shared/foo/src/a.ts"], checkout=tmp_path) == []
        ), entry
        # a literal extensionless tail still completes (both spellings)
        _write(
            tmp_path,
            "app/tsconfig.json",
            json.dumps({"include": ["src", "../shared/*/src"]}),
        )
        assert select_projects_for_delta(projects, ["shared/foo/src/a.ts"], checkout=tmp_path) == [
            "app"
        ], entry
        # a dotted tail stays a file glob
        _write(
            tmp_path,
            "app/tsconfig.json",
            json.dumps({"include": ["src", "../shared/*/*.test.ts"]}),
        )
        assert select_projects_for_delta(projects, ["shared/foo/x.test.ts"], checkout=tmp_path) == [
            "app"
        ], entry
        assert (
            select_projects_for_delta(projects, ["shared/foo/deep/x.test.ts"], checkout=tmp_path)
            == []
        ), entry


def test_delta_does_not_select_a_member_whose_directory_has_no_tsconfig(
    tmp_path: Path,
) -> None:
    """The filter runs before the harness writes the member's `tsconfig.scip.json`,
    which includes only the member's own directory: a config-less member emits
    nothing outside it, so an outside TypeScript change must not select it, mark
    its paths owned, or keep the unowned-file full-set fallback from running."""
    projects = ["packages/c", "packages/d"]
    (tmp_path / "packages/c").mkdir(parents=True)
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["packages/c/src/a.ts"], checkout=tmp_path) == [
        "packages/c"
    ]


def test_delta_still_selects_a_member_whose_tsconfig_cannot_be_read(
    tmp_path: Path,
) -> None:
    """A config that exists but does not parse keeps the emit-all meaning of None."""
    projects = ["packages/c", "packages/d"]
    _write(tmp_path, "packages/c/tsconfig.json", "{ not json")
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/c"
    ]


def test_filter_reads_outside_includes_from_the_checkout(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "packages/c/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/*.ts"]}),
    )
    _write(tmp_path, "packages/d/tsconfig.json", json.dumps({"include": ["src"]}))
    changed = tmp_path / "changed.txt"
    changed.write_bytes(b"shared/util.ts\0")
    out = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "filter",
            "--checkout",
            str(tmp_path),
            "--changed-file-list",
            str(changed),
            "--",
            "packages/c",
            "packages/d",
        ],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout == b"packages/c\0"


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
        json.dumps(
            {
                "include": ["src"],
                "references": [{"path": "../lib"}, {"path": "../util"}, {"path": "../pkg"}],
            }
        ),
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
    _write(
        tmp_path,
        "packages/pkg/tsconfig.json",
        json.dumps({"include": ["src", "../pkg*.ts"]}),
    )
    known = ["packages/app", "packages/lib", "packages/util", "packages/pkg"]
    runs, merge = plan_project_runs(tmp_path, ["packages/app"], known)
    assert [(run.target, run.drop_references) for run in runs] == [
        (str(tmp_path / "packages/lib"), False),
        (str(tmp_path / "packages/util"), False),
        (str(tmp_path / "packages/pkg"), False),
        ("packages/app", True),
    ]
    assert merge == [
        (0, "packages/app"),
        (1, "packages/app"),
        (2, "packages/app"),
        (3, "packages/app"),
    ]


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


def test_delta_keeps_a_dot_prefixed_glob_component_after_a_directory(tmp_path: Path) -> None:
    """`../shared/.*.ts` from member `app` names hidden files in `shared`: the
    directory normalizes on its own and the glob component keeps its leading
    dot, so the delta and failed-member ownership both see `shared/.helper.ts`."""
    projects = ["app", "other"]
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["src", "../shared/.*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/.helper.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["shared/helper.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/.helper.tsx"], checkout=tmp_path) == []


def test_delta_and_ownership_treat_a_same_folder_hidden_glob_as_inside(tmp_path: Path) -> None:
    """`.*` in member `app` names hidden files in its own folder: its container
    is `app`, not its parent, so it selects no sibling and marks no sibling
    failed, while a hidden file inside the member still selects it."""
    projects = ["app", "other"]
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": [".*"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["app/.hidden.ts"], checkout=tmp_path) == ["app"]
    assert select_projects_for_delta(projects, ["app-extra.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["app.ts"], checkout=tmp_path) == []
    assert _MOD._outside_entries(tmp_path / "app/tsconfig.json", tmp_path / "app", tmp_path) == []
    assert _MOD._files_stay_in(tmp_path / "app/tsconfig.json", tmp_path / "app") is True


def test_delta_keeps_a_dot_glob_from_an_extended_config(tmp_path: Path) -> None:
    """A shared config's `.*` names hidden files at its own directory, not
    every file beside the member it configures."""
    projects = ["packages/app", "packages/other"]
    _write(tmp_path, "tsconfig.shared.json", json.dumps({"include": [".*"]}))
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"extends": "../../tsconfig.shared.json", "include": ["src"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, [".hidden.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["visible.ts"], checkout=tmp_path) == []


def test_entry_container_normalizes_only_the_directory_and_keeps_the_glob_component(
    tmp_path: Path,
) -> None:
    app = tmp_path / "app"
    shared = tmp_path / "shared"
    assert _MOD._entry_container(".*", app) == ("", str(app))
    assert _MOD._entry_container("./.*.ts", app) == ("./", str(app))
    assert _MOD._entry_container("..*.ts", app) == ("", str(app))
    assert _MOD._entry_container("../shared/.*.ts", app) == ("../shared/", str(shared))
    assert _MOD._entry_container("../shared/helper.ts", app) == (
        "../shared/helper.ts",
        str(shared / "helper.ts"),
    )
    assert _MOD._entry_container("../shared/..*.ts", app) == ("../shared/", str(shared))
    assert _MOD._entry_container("../shared/../.*.ts", app) == ("../shared/../", str(tmp_path))
    assert _MOD._entry_container("./.eslintrc.json", app) == (
        "./.eslintrc.json",
        str(app / ".eslintrc.json"),
    )
    backslash = chr(92)
    assert _MOD._entry_container(f"..{backslash}shared{backslash}*.ts", app) == (
        "../shared/",
        str(shared),
    )


def test_plan_skips_a_reference_whose_hidden_glob_stays_in_a_sibling_member(
    tmp_path: Path,
) -> None:
    """`.*` in a package member stays in that member's directory: a root
    member's reference to it does not run, because the more specific member
    owns every document it emits."""
    _write(
        tmp_path,
        "tsconfig.repo.json",
        json.dumps(
            {
                "include": ["*.ts"],
                "references": [{"path": "./packages/a/tsconfig.build.json"}],
            }
        ),
    )
    _write(tmp_path, "packages/a/tsconfig.build.json", json.dumps({"include": [".*"]}))
    known = ["packages/a", "tsconfig.repo.json"]
    runs, merge = plan_project_runs(tmp_path, ["tsconfig.repo.json"], known)
    assert [run.target for run in runs] == ["tsconfig.repo.json"]
    assert merge == [(0, "tsconfig.repo.json")]


def test_delta_glob_wildcard_does_not_match_a_leading_dot_component(tmp_path: Path) -> None:
    """TypeScript's `*` and `**` wildcards do not match a dot-leading file or
    directory unless the pattern spells the dot: a visible outside glob leaves
    hidden files and directories alone, while an explicit dot glob keeps them."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/*.ts", "../../shared/**/*.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/.helper.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/a/.helper.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(projects, ["shared/.hidden/util.ts"], checkout=tmp_path) == []


def test_delta_glob_question_at_component_start_does_not_match_a_leading_dot(
    tmp_path: Path,
) -> None:
    """TypeScript's `?` at a component start excludes `.` and `/`; a later `?`
    still matches any non-separator character."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/?helper.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/1helper.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/.helper.ts"], checkout=tmp_path) == []
    assert _MOD._entry_matches("shared/helper.ts", "shared/?elper.ts")
    assert not _MOD._entry_matches("shared/.helper.ts", "shared/?elper.ts")
    assert _MOD._entry_matches("shared/h.lper.ts", "shared/h?lper.ts")
    assert not _MOD._entry_matches("shared/.b.ts", "shared/??.ts")
    assert _MOD._entry_matches("shared/ab.ts", "shared/??.ts")
    assert not _MOD._entry_matches("shared/.helper.ts", "shared/?*.ts")
    assert _MOD._entry_matches("shared/helper.ts", "shared/?*.ts")
    assert not _MOD._entry_matches("shared/.helper.ts", "shared/*?.ts")
    assert _MOD._entry_matches("shared/a.ts", "shared/*?.ts")


def test_delta_glob_double_star_inside_a_component_stays_in_one_component(
    tmp_path: Path,
) -> None:
    """`**` is recursive only as a whole component; inside `foo**bar.ts` each
    `*` stays in one component, and `**.ts` stays a component glob that can
    still match a dot-leading name."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/foo**bar.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/fooXbarbar.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/fooX/barbar.ts"], checkout=tmp_path) == []
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**.ts"]}),
    )
    assert select_projects_for_delta(projects, ["shared/.helper.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["shared/a/util.ts"], checkout=tmp_path) == []


def test_delta_glob_double_star_excludes_package_directories(tmp_path: Path) -> None:
    """`**` does not descend into node_modules, bower_components or
    jspm_packages unless the path names one literally."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/**/*.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/pkg/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert (
        select_projects_for_delta(projects, ["shared/node_modules/pkg/x.ts"], checkout=tmp_path)
        == []
    )
    assert (
        select_projects_for_delta(projects, ["shared/bower_components/pkg/x.ts"], checkout=tmp_path)
        == []
    )
    assert _MOD._entry_matches("shared/node_modules/x.ts", "shared/node_modules/*.ts")


def test_delta_explicit_node_modules_include_matches_with_an_empty_exclude(
    tmp_path: Path,
) -> None:
    """A literal node_modules include still names its files with `exclude: []`;
    the package-folder guard applies only to wildcard components."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../node_modules/foo/*.ts"], "exclude": []}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["node_modules/foo/x.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(projects, ["node_modules/bar/x.ts"], checkout=tmp_path) == []


def test_a_nested_umbrella_config_change_selects_every_member() -> None:
    """A tsconfig in a member's ancestor directory — a nested umbrella
    `discover` walked, which adds or removes members — counts as shared: it
    selects them all. A member's own config still selects only that member."""
    projects = ["packages/app", "libs/core", "libs/util"]
    assert select_projects_for_delta(projects, ["libs/tsconfig.json"]) == projects
    assert select_projects_for_delta(projects, ["libs/tsconfig.base.json"]) == projects
    assert select_projects_for_delta(projects, ["libs/core/tsconfig.json"]) == ["libs/core"]
    # a config outside every member's scope is one discovery may have walked:
    # a referenced umbrella need not sit below the umbrella's own directory, so
    # the selector cannot tell it from a nested umbrella and keeps the full set
    assert select_projects_for_delta(projects, ["tools/tsconfig.json"]) == projects
    # a config beside an explicit-file member is not that member's stop
    # config: discovery may have reached it through another umbrella, so it
    # keeps the full set
    assert select_projects_for_delta(
        ["packages/app/tsconfig.build.json", "libs/core"], ["packages/app/tsconfig.json"]
    ) == ["packages/app/tsconfig.build.json", "libs/core"]


def test_a_sibling_umbrella_change_selects_every_member(tmp_path: Path) -> None:
    """A referenced member need not sit below the umbrella's directory: a root
    config may reference `configs/tsconfig.json`, whose own references name
    sibling directories. Changing only that file adds and removes members
    (discovery walks `[a, b]`, then `[b, c]`), yet no member is under `configs/`,
    so the selector owns nothing: it keeps the full set, and the rebuild covers
    the member that entered and the one that left."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "configs"}]}),
    )
    _write(
        tmp_path,
        "configs/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../a"}, {"path": "../b"}]}),
    )
    for member in ("a", "b", "c"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    assert discover_umbrella_projects(tmp_path) == ["a", "b"]
    # The window changes only the sibling umbrella; a [] selection would leave
    # the departing member live and miss the entering one.
    assert select_projects_for_delta(["a", "b"], ["configs/tsconfig.json"]) == ["a", "b"]
    _write(
        tmp_path,
        "configs/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../b"}, {"path": "../c"}]}),
    )
    assert discover_umbrella_projects(tmp_path) == ["b", "c"]
    assert select_projects_for_delta(["b", "c"], ["configs/tsconfig.json"]) == ["b", "c"]


def test_a_member_stop_config_selects_only_its_member() -> None:
    """A member's own config is the one config `discover` read and stopped at
    for that member: a leaf's change adds and removes no member, so it selects
    only that member. Any deeper config in the member's directory is one
    discovery may have expanded through, and selects them all."""
    projects = ["packages/app", "libs/core"]
    assert select_projects_for_delta(projects, ["libs/core/tsconfig.json"]) == ["libs/core"]
    assert select_projects_for_delta(projects, ["libs/core/tools/tsconfig.json"]) == projects


def test_an_explicit_file_member_stop_config_selects_only_that_member() -> None:
    """A member named by its config file has that file as its stop config:
    changing it selects only that member, and a sibling member is untouched."""
    projects = ["packages/app/tsconfig.build.json", "libs/core"]
    assert select_projects_for_delta(projects, ["packages/app/tsconfig.build.json"]) == [
        "packages/app/tsconfig.build.json"
    ]


def test_a_config_change_in_another_path_spelling_keeps_the_full_set() -> None:
    """Changed paths are normalized before matching: a leading `./` or a
    backslash does not let a walked config past the conservative rule."""
    projects = ["libs/core", "libs/util"]
    assert select_projects_for_delta(projects, ["./libs/core/tools/tsconfig.json"]) == projects
    assert select_projects_for_delta(projects, ["libs\\core\\tools\\tsconfig.json"]) == projects


def test_a_member_directory_named_like_a_config_stays_conservative() -> None:
    """A member *directory* named `x.json` is a member, not an explicit file:
    discovery reads `x.json/tsconfig.json`, which is not that member's stop
    config, so its change keeps the full set — conservative, and never a
    missed member."""
    assert select_projects_for_delta(["x.json", "y"], ["x.json/tsconfig.json"]) == [
        "x.json",
        "y",
    ]


def test_a_collapsed_hub_selects_every_member_by_its_base_config() -> None:
    """A root may reference a hub directly: when the hub collapses into a
    leaf, its own config becomes a member's stop config, and the head tree
    cannot tell it from a leaf that always was one. With the changed config's
    content at BASE, the selector sees it was an umbrella there — the change
    retired the members it expanded — and keeps the full set. A stop config
    that was a leaf at BASE adds and removes no member: it selects only its
    member."""
    projects = ["hub", "other"]
    hub_umbrella = {"files": [], "references": [{"path": "../a"}, {"path": "../b"}]}
    hub_leaf = {"include": ["src"]}
    # without the base content the selector keeps its conservative fallback
    assert select_projects_for_delta(projects, ["hub/tsconfig.json"]) == ["hub"]
    assert (
        select_projects_for_delta(
            projects, ["hub/tsconfig.json"], {"hub/tsconfig.json": hub_umbrella}
        )
        == projects
    )
    # a leaf at BASE was a member there too: its change retires no member
    assert select_projects_for_delta(
        projects, ["hub/tsconfig.json"], {"hub/tsconfig.json": hub_leaf}
    ) == ["hub"]
    # the same collapse through an explicit-file member
    assert select_projects_for_delta(
        ["app/tsconfig.build.json", "libs/core"],
        ["app/tsconfig.build.json"],
        {"app/tsconfig.build.json": hub_umbrella},
    ) == ["app/tsconfig.build.json", "libs/core"]
    # a nested hub's collapse reads the same way
    assert select_projects_for_delta(
        ["app", "app/hub", "other"],
        ["app/hub/tsconfig.json"],
        {"app/hub/tsconfig.json": {"files": [], "references": [{"path": "../../a"}]}},
    ) == ["app", "app/hub", "other"]
    # an unrelated config's base content selects nothing extra
    assert select_projects_for_delta(
        projects, ["hub/tsconfig.json"], {"other/tsconfig.json": hub_umbrella}
    ) == ["hub"]


def test_an_explicit_member_named_by_a_non_tsconfig_json_selects_itself() -> None:
    """Discovery accepts any explicit `.json` reference, so `app/build.json`
    is a member. Changing that member's own config is its own change: it
    selects that member even though the resolution-change name guard only
    knows tsconfig names."""
    assert select_projects_for_delta(["app/build.json", "libs/core"], ["app/build.json"]) == [
        "app/build.json"
    ]
    # a jsconfig member's own config is its own change too
    assert select_projects_for_delta(["web/jsconfig.json", "lib"], ["web/jsconfig.json"]) == [
        "web/jsconfig.json"
    ]
    # and its collapse is the same collapse: an umbrella at BASE keeps the
    # full set whatever the member's config is named
    assert select_projects_for_delta(
        ["app/build.json", "libs/core"],
        ["app/build.json"],
        {"app/build.json": {"files": [], "references": [{"path": "../a"}]}},
    ) == ["app/build.json", "libs/core"]
    assert select_projects_for_delta(
        ["app/build.json", "libs/core"],
        ["app/build.json"],
        {"app/build.json": {"include": ["src"]}},
    ) == ["app/build.json"]
    # the same collapse one level up: a member the root names by an explicit
    # .json at the checkout root reads BASE too — the root guard must not
    # outrank the stop-config lookup
    assert select_projects_for_delta(
        ["build.json", "other"],
        ["build.json"],
        {"build.json": {"files": [], "references": [{"path": "a"}]}},
    ) == ["build.json", "other"]
    # a root member whose BASE config was a leaf retires no member
    assert select_projects_for_delta(
        ["build.json", "other"], ["build.json"], {"build.json": {"include": ["src"]}}
    ) == ["build.json"]
    # a root tsconfig is shared already: unchanged, the root guard still owns it
    assert select_projects_for_delta(
        ["tsconfig.json", "other"],
        ["tsconfig.json"],
        {"tsconfig.json": {"files": [], "references": [{"path": "a"}]}},
    ) == ["tsconfig.json", "other"]


def test_has_config_recognises_an_explicit_member_config(tmp_path: Path) -> None:
    """`has-config` gates the config-only rebuild: it must recognise the same
    set the selector treats as a member's own change, or a config-only window
    reindexes members and exits without converting, and the worker advances
    the watermark over a delta never made."""
    changed = tmp_path / "changed.txt"
    deleted = tmp_path / "deleted.txt"
    changed.write_bytes(b"packages/app/build.json\0")
    deleted.write_bytes(b"")

    def run(*projects: str) -> int:
        return subprocess.run(
            [
                sys.executable,
                str(_SCRIPT),
                "has-config",
                "--changed-file-list",
                str(changed),
                "--deleted-file-list",
                str(deleted),
                "--",
                *projects,
            ],
            capture_output=True,
        ).returncode

    assert run("packages/app/build.json", "libs/core") == 0
    # not a member's own config: unowned, so it rebuilds no one
    assert run("libs/core") == 1
    # the deletion rides the deleted list the harness also passes
    changed.write_bytes(b"")
    deleted.write_bytes(b"packages/app/build.json\0")
    assert run("packages/app/build.json", "libs/core") == 0
    # the tsconfig name guard still owns every tsconfig*
    changed.write_bytes(b"libs/core/tsconfig.json\0")
    deleted.write_bytes(b"")
    assert run("libs/core") == 0


def test_a_json_array_at_base_is_not_a_config(tmp_path: Path) -> None:
    """`_base_config` must reject a non-object JSON at BASE the way
    `load_tsconfig` does: a fixture like `[1, 2]` is not a config, and
    handing it to `is_umbrella_tsconfig` raises instead of selecting."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True
        ).stdout.decode()

    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    fixture = repo / "fixtures"
    fixture.mkdir()
    (fixture / "rows.json").write_text("[1, 2]\n")
    (repo / "tsconfig.json").write_text(json.dumps({"include": ["*.ts"]}))
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = git("rev-parse", "HEAD").strip()
    assert _MOD._base_config(repo, base, "fixtures/rows.json") is None
    assert _MOD._base_config(repo, base, "tsconfig.json") == {"include": ["*.ts"]}
    assert _MOD._base_config(repo, base, "missing.json") is None


def test_an_expanded_hub_config_change_selects_every_member(tmp_path: Path) -> None:
    """The root references `app`, `app/hub/build.json` and `other`; the hub
    config is an umbrella (`files: []`, references `../../a`). Discovery
    names `[app, a, other]`, then `[app, b, other]` — the hub itself is
    absent from the member list and its name is no tsconfig, so neither the
    leaf stop-config rule nor the name guard sees its change. With the
    expanded set from discovery, the change keeps the full set: `b` runs and
    `a` retires."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "app"},
                    {"path": "app/hub/build.json"},
                    {"path": "other"},
                ],
            }
        ),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for member in ("a", "b"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    hub = {"files": [], "references": [{"path": "../../b"}]}
    _write(tmp_path, "app/hub/build.json", json.dumps(hub))
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["app", "b", "other"]
    expanded = expanded_config_paths(tmp_path)
    assert expanded == {"app/hub/build.json"}
    change = ["app/hub/build.json"]
    # without the expanded set the change selects nothing and gates nothing
    assert select_projects_for_delta(projects, change) == []
    assert select_projects_for_delta(projects, change, None, expanded) == projects
    # and has-config sees it: the config-only window must convert what it
    # reindexed, with the checkout to discover the expanded config from
    changed = tmp_path / "changed.txt"
    changed.write_bytes(os.fsencode(change[0]) + b"\0")
    deleted = tmp_path / "deleted.txt"
    deleted.write_bytes(b"")
    for extra in ([], ["--checkout", str(tmp_path)]):
        rc = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT),
                "has-config",
                "--changed-file-list",
                str(changed),
                "--deleted-file-list",
                str(deleted),
                *extra,
                "--",
                *projects,
            ],
            capture_output=True,
        ).returncode
        assert rc == (1 if not extra else 0)


def test_a_deleted_explicit_member_reads_its_base_config_too() -> None:
    """Deleting an explicit member's config is that member's own change:
    HEAD discovery still names the member (the reference resolves to nothing,
    and a missing directory is still a member), so the pass indexes it, the
    indexer fails it, and the worker keeps its rows as skipped — unless it
    was an umbrella at BASE, whose deletion retired the members it expanded:
    only the full set retires their rows."""
    projects = ["app/build.json", "other", "libs/core"]
    deleted = ["app/build.json"]
    assert select_projects_for_delta(
        projects, deleted, {"app/build.json": {"include": ["src"]}}
    ) == ["app/build.json"]
    assert (
        select_projects_for_delta(
            projects,
            deleted,
            {"app/build.json": {"files": [], "references": [{"path": "../a"}]}},
        )
        == projects
    )


def test_a_hub_that_collapsed_to_a_member_change_selects_every_member(tmp_path: Path) -> None:
    """A hub inside a member that collapsed into a leaf since the last pass
    retired the members it used to expand (discovery walked `[app, a, other]`,
    now names `[app, app/hub, other]`). Its config is now a member's stop
    config, but it sits below the member `app`: the selector cannot tell it
    from a hub that is one, and only the full set retires `a`'s rows."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"files": [], "references": [{"path": "app"}, {"path": "app/hub"}, {"path": "other"}]}
        ),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "app/hub/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["app", "app/hub", "other"]
    assert select_projects_for_delta(projects, ["app/hub/tsconfig.json"]) == projects


def test_a_hub_inside_a_member_change_selects_every_member(tmp_path: Path) -> None:
    """A root may reference a member and a hub inside it: `app/hub` holds an
    umbrella whose references name members outside `app`. Changing the hub's
    reference swaps a member (discovery walks `[app, a, other]`, then
    `[app, b, other]`), yet the hub sits below the member `app`, so a rule
    keyed on member scopes owns it for `app` alone and the swap is missed. The
    hub is not the config discovery stopped at for any member, so the
    selector keeps the full set: the rebuild covers the member that entered
    and the full pass retires the one that left."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {"files": [], "references": [{"path": "app"}, {"path": "app/hub"}, {"path": "other"}]}
        ),
    )
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for member in ("a", "b"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for hub in ({"path": "../../a"}, {"path": "../../b"}):
        _write(
            tmp_path,
            "app/hub/tsconfig.json",
            json.dumps({"files": [], "references": [hub]}),
        )
        projects = discover_umbrella_projects(tmp_path)
        # the window changed only the hub; a [app] selection would leave the
        # departing member live and miss the entering one
        assert select_projects_for_delta(projects, ["app/hub/tsconfig.json"]) == projects
    assert discover_umbrella_projects(tmp_path) == ["app", "b", "other"]


def test_filter_reads_base_only_for_config_names(tmp_path: Path) -> None:
    """The filter reads BASE only for config names. An explicit member's own
    config named something other than tsconfig* (`app/build.json`) still reads
    BASE, so its collapse from an umbrella keeps the full set; a non-member JSON
    fixture is not loaded as a config even when its object has an umbrella's
    shape (it would otherwise force a full rebuild)."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "app/build.json"}, {"path": "other"}]}),
    )
    _write(
        tmp_path,
        "app/build.json",
        json.dumps({"files": [], "references": [{"path": "../extra"}]}),
    )
    _write(tmp_path, "extra/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(
        tmp_path,
        "fixtures/rows.json",
        json.dumps({"files": [], "references": [{"path": "../app"}]}),
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    base = (
        subprocess.run(
            ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )
    _write(tmp_path, "app/build.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "fixtures/rows.json", json.dumps({"a": 2}))
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "head",
        ],
        check=True,
        capture_output=True,
    )
    changed = tmp_path / "changed.txt"
    deleted = tmp_path / "deleted.txt"
    deleted.write_bytes(b"")

    def run(*paths: str) -> list[str]:
        changed.write_bytes(b"".join(os.fsencode(path) + b"\0" for path in paths))
        proc = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT),
                "filter",
                "--changed-file-list",
                str(changed),
                "--deleted-file-list",
                str(deleted),
                "--base-rev",
                base,
                "--checkout",
                str(tmp_path),
                "--",
                "app/build.json",
                "other",
            ],
            check=True,
            capture_output=True,
        )
        return [name for name in proc.stdout.decode().split("\0") if name]

    # the fixture's object looks like an umbrella but it is not a config
    assert run("fixtures/rows.json") == []
    # an explicit member config keeps its BASE content whatever it is named
    assert run("app/build.json") == ["app/build.json", "other"]


def test_delta_config_only_rebuild_includes_competing_outside_emitters(
    tmp_path: Path,
) -> None:
    """alpha and zeta both include ../shared/**/*.ts; changing only zeta's
    tsconfig rebuilds its whole index, so a delta selecting zeta alone would
    convert zeta's shared copy and overwrite alpha's preferred rows. The
    competing emitter alpha must be selected too."""
    projects = ["alpha", "zeta"]
    shared_include = ["src", "../shared/**/*.ts"]
    alpha_config = {
        "include": shared_include,
        "compilerOptions": {"paths": {"lib": ["./lib.ts"]}},
    }
    zeta_config = {
        "include": shared_include,
        "compilerOptions": {"strict": True, "paths": {"lib": ["./lib.ts"]}},
    }
    _write(tmp_path, "alpha/tsconfig.json", json.dumps(alpha_config))
    _write(tmp_path, "zeta/tsconfig.json", json.dumps(zeta_config))
    _write(tmp_path, "shared/util.ts", 'import { helper } from "lib";\n')
    assert select_projects_for_delta(projects, ["zeta/tsconfig.json"], checkout=tmp_path) == [
        "alpha",
        "zeta",
    ]
    # an ordinary TypeScript change still narrows to its own member
    assert select_projects_for_delta(projects, ["zeta/src/z.ts"], checkout=tmp_path) == ["zeta"]


def test_delta_config_drop_rebuilds_competing_emitters(tmp_path: Path) -> None:
    """alpha and zeta both include ../shared/**/*.ts and resolve `lib` to their
    own helper; alpha then drops that include (keeping its local files). The
    overlapping emitters are no longer visible from HEAD alone, yet a full pass
    switches shared/util.ts to zeta's helper, so the config drop keeps every
    member in the delta rather than leaving alpha's old shared rows in place."""
    projects = ["alpha", "zeta"]
    shared_include = ["src", "../shared/**/*.ts"]
    alpha_config = {
        "include": ["src"],
        "compilerOptions": {"paths": {"lib": ["./lib.ts"]}},
    }
    zeta_config = {
        "include": shared_include,
        "compilerOptions": {"strict": True, "paths": {"lib": ["./lib.ts"]}},
    }
    base_alpha_config = {
        "include": shared_include,
        "compilerOptions": {"paths": {"lib": ["./lib.ts"]}},
    }
    _write(tmp_path, "alpha/tsconfig.json", json.dumps(alpha_config))
    _write(tmp_path, "zeta/tsconfig.json", json.dumps(zeta_config))
    _write(tmp_path, "shared/util.ts", 'import { helper } from "lib";\n')
    assert select_projects_for_delta(
        projects,
        ["alpha/tsconfig.json"],
        {"alpha/tsconfig.json": base_alpha_config},
        checkout=tmp_path,
    ) == ["alpha", "zeta"]


def test_delta_follows_a_members_references_for_an_outside_change(tmp_path: Path) -> None:
    """The root lists alpha and zeta; alpha references ../mid, and only mid
    includes ../shared/**/*.ts. The plan walks that reference and keeps
    shared/util.ts from mid, so changing it selects alpha even though mid is
    not a root member."""
    projects = ["alpha", "zeta"]
    _write(
        tmp_path,
        "alpha/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../mid"}]}),
    )
    _write(tmp_path, "zeta/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "mid/tsconfig.json", json.dumps({"include": ["../shared/**/*.ts"]}))
    _write(tmp_path, "shared/util.ts", 'import { helper } from "lib";\n')
    assert select_projects_for_delta(projects, ["shared/util.ts"], checkout=tmp_path) == ["alpha"]
    runs, merge = plan_project_runs(tmp_path, ["alpha", "zeta"], projects)
    assert [run.target for run in runs] == [str(tmp_path / "mid"), "alpha", "zeta"]
    assert merge == [(0, "alpha"), (1, "alpha"), (2, "zeta")]


def test_delta_follows_a_members_reference_for_a_local_change(tmp_path: Path) -> None:
    """The root lists alpha and zeta; alpha references ../mid, and mid includes
    ../shared/**/*.ts so the merge keeps it for alpha. mid's local files are
    unowned outside documents merged into alpha's index, so changing one
    selects alpha even though mid is not a root member."""
    projects = ["alpha", "zeta"]
    _write(
        tmp_path,
        "alpha/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": "../mid"}]}),
    )
    _write(tmp_path, "zeta/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "mid/tsconfig.json", json.dumps({"include": ["src", "../shared/**/*.ts"]}))
    _write(tmp_path, "mid/src/local.ts", "export {}\n")
    _write(tmp_path, "shared/util.ts", "export {}\n")
    assert select_projects_for_delta(projects, ["mid/src/local.ts"], checkout=tmp_path) == ["alpha"]
    runs, merge = plan_project_runs(tmp_path, ["alpha", "zeta"], projects)
    assert [run.target for run in runs] == [str(tmp_path / "mid"), "alpha", "zeta"]
    assert merge == [(0, "alpha"), (1, "alpha"), (2, "zeta")]


def test_delta_dropped_reference_rebuilds_competing_emitters(tmp_path: Path) -> None:
    """alpha references ../mid at BASE, and mid includes ../shared/**/*.ts;
    alpha drops that reference at HEAD while zeta keeps including shared. The
    preferred outside document switches from mid to zeta on a full pass, so
    the dropped reference must keep every member in the delta."""
    projects = ["alpha", "zeta"]
    base_alpha_config = {"include": ["src"], "references": [{"path": "../mid"}]}
    _write(tmp_path, "alpha/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "zeta/tsconfig.json", json.dumps({"include": ["src", "../shared/**/*.ts"]}))
    _write(tmp_path, "mid/tsconfig.json", json.dumps({"include": ["src", "../shared/**/*.ts"]}))
    _write(tmp_path, "shared/util.ts", "export {}\n")
    assert select_projects_for_delta(
        projects,
        ["alpha/tsconfig.json"],
        {"alpha/tsconfig.json": base_alpha_config},
        checkout=tmp_path,
    ) == ["alpha", "zeta"]


def test_delta_ancestor_reference_covers_files_outside_the_member_scopes(
    tmp_path: Path,
) -> None:
    """app references its parent packages, whose own config includes shared, so
    the merge keeps packages' project for app. packages is an ancestor of both
    members: its child directories that hold no member scope stay unowned
    outside documents of app's merged index, so a change there selects app,
    while the sibling's own files keep the sibling as their owner."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": ".."}]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/tsconfig.json", json.dumps({"include": ["shared"]}))
    _write(tmp_path, "packages/shared/util.ts", "export {}\n")
    assert select_projects_for_delta(
        projects,
        ["packages/shared/util.ts", "packages/app/src/a.ts"],
        checkout=tmp_path,
    ) == ["packages/app"]
    assert select_projects_for_delta(projects, ["packages/other/src/b.ts"], checkout=tmp_path) == [
        "packages/other"
    ]
    assert select_projects_for_delta(
        projects,
        ["packages/shared/util.ts", "packages/other/src/b.ts"],
        checkout=tmp_path,
    ) == ["packages/app", "packages/other"]


def test_delta_ancestor_reference_selects_the_keeping_member_for_a_lone_file(
    tmp_path: Path,
) -> None:
    """The same parent project kept for app: a window holding only the file
    under packages/shared is not unowned — app's merged index contains it — so
    the delta reindexes app rather than selecting no member at all."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": ".."}]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/tsconfig.json", json.dumps({"include": ["shared"]}))
    _write(tmp_path, "packages/shared/util.ts", "export {}\n")
    assert select_projects_for_delta(projects, ["packages/shared/util.ts"], checkout=tmp_path) == [
        "packages/app"
    ]


def test_delta_ancestor_reference_covers_a_deleted_child_directory(
    tmp_path: Path,
) -> None:
    """The same parent project kept for app, and a file deleted under
    packages/legacy: git removed the now-empty directory, so HEAD's listing of
    packages no longer names that child. The change still lands in app's
    merged index, so app is selected; the sibling keeps its own files, a file
    directly in the ancestor keeps the unowned fallback, and a lone such file
    still selects nothing."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src"], "references": [{"path": ".."}]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "packages/tsconfig.json", json.dumps({"include": ["shared"]}))
    _write(tmp_path, "packages/shared/util.ts", "export {}\n")
    assert select_projects_for_delta(projects, ["packages/legacy/gone.ts"], checkout=tmp_path) == [
        "packages/app"
    ]
    assert select_projects_for_delta(
        projects,
        ["packages/legacy/gone.ts", "packages/other/src/b.ts"],
        checkout=tmp_path,
    ) == ["packages/app", "packages/other"]
    assert select_projects_for_delta(projects, ["packages/index.ts"], checkout=tmp_path) == []
    assert select_projects_for_delta(
        projects,
        ["packages/index.ts", "packages/other/src/b.ts"],
        checkout=tmp_path,
    ) == ["packages/app", "packages/other"]


def test_delta_glob_star_at_component_start_never_consumes_a_leading_dot(
    tmp_path: Path,
) -> None:
    """A component-start star is optional (so *foo.ts names foo.ts) but TS
    still rejects a dot-leading name: the literal dot after the star in
    `*.helper.ts` cannot consume `.helper.ts`."""
    projects = ["packages/app", "packages/other"]
    _write(
        tmp_path,
        "packages/app/tsconfig.json",
        json.dumps({"include": ["src", "../../shared/*.helper.ts"]}),
    )
    _write(tmp_path, "packages/other/tsconfig.json", json.dumps({"include": ["src"]}))
    assert select_projects_for_delta(projects, ["shared/.helper.ts"], checkout=tmp_path) == []
    assert not _MOD._entry_matches("shared/.helper.ts", "shared/*.helper.ts")
    assert _MOD._entry_matches("shared/x.helper.ts", "shared/*.helper.ts")
    assert _MOD._entry_matches("shared/foo.ts", "shared/*foo.ts")
    assert not _MOD._entry_matches("shared/.foo.ts", "shared/*foo.ts")
    assert _MOD._entry_matches("shared/foo.ts", "shared/*.ts")
    assert not _MOD._entry_matches("shared/.ts", "shared/*.ts")
