"""Umbrella-root discovery and delta project selection for the TypeScript tier."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_ts_projects.py"
_SPEC = importlib.util.spec_from_file_location("scip_ts_projects", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
discover_umbrella_projects = _MOD.discover_umbrella_projects
is_umbrella_tsconfig = _MOD.is_umbrella_tsconfig
plan_project_runs = _MOD.plan_project_runs
write_plan = _MOD.write_plan
select_projects_for_delta = _MOD.select_projects_for_delta

# Discovery, plan and merge read project file lists with the TypeScript compiler.
pytestmark = pytest.mark.usefixtures("ts_compiler")


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _extended_config(config: Path, spec: str) -> Path | None:
    """The file `_extended_place` finds for an `extends` entry, None when it finds none."""
    found = _MOD._extended_place(config, spec)
    return None if found is None else found[0]


def test_solution_style_root_is_an_umbrella() -> None:
    assert is_umbrella_tsconfig({"files": [], "references": [{"path": "packages/app"}]})
    assert is_umbrella_tsconfig({"files": [], "include": [], "references": [{"path": "a"}]})
    assert not is_umbrella_tsconfig(
        {"files": [], "include": ["src"], "references": [{"path": "a"}]}
    )
    assert not is_umbrella_tsconfig({"compilerOptions": {}, "include": ["src"]})
    assert not is_umbrella_tsconfig({"references": [{"path": "packages/app"}]})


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


def _hub_layout(root: Path) -> list[str]:
    """The root names the hub `libs` (`files: []`), which names `core` and `util`."""
    _write(
        root,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "packages/app"}, {"path": "libs"}]}),
    )
    _write(root, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(
        root,
        "libs/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "core"}, {"path": "util"}]}),
    )
    _write(root, "libs/core/tsconfig.json", json.dumps({"include": ["src"]}))
    _write(root, "libs/util/tsconfig.json", json.dumps({"include": ["src"]}))
    return discover_umbrella_projects(root)


def test_the_umbrella_configs_are_the_root_and_each_nested_hub(tmp_path: Path) -> None:
    _hub_layout(tmp_path)
    assert _MOD.umbrella_configs(tmp_path) == {"tsconfig.json", "libs/tsconfig.json"}
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src"]}))
    assert _MOD.umbrella_configs(tmp_path) == frozenset()


def test_the_hubs_at_a_base_are_its_umbrella_configs_and_the_links_a_hub_can_pass(
    tmp_path: Path,
) -> None:
    """Of the window's paths, those that held an umbrella config at the base, with
    comments, under a tsconfig name, a member's own config's or one a `.json` link leads
    to, a tsconfig blob past the read limit, which is not read (a regular config's here),
    or a link named as a config or one that does not lead to a regular file there: to a
    directory, a missing path or outside the tree. A regular config, a tsconfig nested too
    deep for the parser, a file that is no JSON object, a hub's shape under another name,
    a `.json` of a hub's shape or past the limit that is no project's config, a manifest
    past the limit, a link to a regular file (through another link too), a TypeScript
    file and a path the base lacks are none."""
    hub = '{"files": [], // a hub\n "references": [{"path": "../a"}]}'
    _write(tmp_path, "hubs/tsconfig.json", hub)
    _write(tmp_path, "hubs/one.json", hub)  # the own config of a member the pass names
    _write(tmp_path, "fixtures/hub.json", hub)  # a hub's shape, no project's config
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["."]}))
    big = json.dumps({"include": ["."], "x": "y" * 2**20})
    _write(tmp_path, "big/tsconfig.json", big)  # unread
    _write(tmp_path, "fixtures/big.json", big)  # unread, no project's config
    _write(tmp_path, "big/package.json", big)  # unread, a manifest is no hub
    _write(tmp_path, "notes.txt", "[1, 2]")
    _write(tmp_path, "hub.cfg", hub)  # a hub's shape, under a name tsc reads no config by
    _write(tmp_path, "deep/one.cfg", hub)  # the same, read through `deep.json`
    _write(tmp_path, "nested/tsconfig.json", "[" * 100_000 + "]" * 100_000)
    _write(tmp_path, "LICENSE", "text\n")
    _write(tmp_path, "a/x.ts", "export const x = 1;\n")
    for link, target in (
        ("linked", "hubs"),  # a directory
        ("cfg.json", "a/tsconfig.json"),  # named as a config
        ("gone", "missing"),
        ("chained", "linked/one.json"),  # a regular file, through another link
        ("deep.json", "deep/one.cfg"),  # named as a config
        ("up", "../elsewhere"),
        ("docs/LICENSE", "../LICENSE"),  # a regular file, by `..`
        ("docs/hubs", "../linked/x/../.."),  # back out of a link: where the link leads
        ("license-link", "LICENSE"),  # a regular file
        ("a/y.ts", "x.ts"),
    ):
        (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / link).symlink_to(target)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    paths = ["hubs/tsconfig.json", "./hubs/one.json", "fixtures/hub.json", "a/tsconfig.json"]
    paths += ["big/tsconfig.json", "fixtures/big.json", "big/package.json", "notes.txt"]
    paths += ["hub.cfg", "deep/one.cfg"]
    paths += ["nested/tsconfig.json", "a/x.ts", "linked", "cfg.json", "gone", "chained"]
    paths += ["deep.json", "up", "docs/LICENSE", "docs/hubs", "license-link", "a/y.ts"]
    paths += ["deleted/tsconfig.json"]
    assert _MOD.hubs_at(tmp_path, base, paths, ["hubs/one.json", "a"]) == {
        "hubs/tsconfig.json",
        "hubs/one.json",
        "big/tsconfig.json",
        "linked",
        "deep/one.cfg",
        "cfg.json",
        "gone",
        "deep.json",
        "up",
        "docs/hubs",
    }
    # a member's own config of another name is read only as that member's
    assert "hubs/one.json" not in _MOD.hubs_at(tmp_path, base, ["hubs/one.json"])


def test_a_base_the_checkout_cannot_read_fails_the_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`filter --umbrella --base` over a commit git cannot read exits 2 with git's own
    error, where an empty selection would read as no member to index."""
    members = _hub_layout(tmp_path)
    _git(tmp_path, "init", "-q")
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"libs/tsconfig.json\0")
    argv = ["filter", "--checkout", str(tmp_path), "--umbrella", "--base", "0" * 40]
    assert _MOD.main([*argv, "--changed-file-list", str(listed), "--", *members]) == 2
    assert "fatal:" in capsys.readouterr().err


def test_a_change_to_a_nested_hub_keeps_the_full_set(tmp_path: Path) -> None:
    """No member owns `libs/tsconfig.json`, and dropping a reference from it drops a
    member whose files no member owns then: the change keeps the full set, so every
    member rebuilds. A member list SCIP_TS_PROJECTS names does not come from the hub, and
    without `--umbrella` the change selects none."""
    members = _hub_layout(tmp_path)
    hubs = _MOD.umbrella_configs(tmp_path)
    assert select_projects_for_delta(members, ["libs/tsconfig.json"], hubs=hubs) == members
    assert select_projects_for_delta(members, ["libs/tsconfig.json"]) == []
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    for flags, selected in (("--umbrella",), members), ((), []):
        out = _run("filter", tmp_path, "libs/tsconfig.json", *flags, "--", *members)
        assert out.returncode == 0, out.stderr
        assert [p for p in out.stdout.decode().split("\0") if p] == selected


@pytest.mark.parametrize("linked", ["file", "directory"])
def test_retargeting_a_link_to_a_nested_hub_keeps_the_full_set(tmp_path: Path, linked: str) -> None:
    """The root names `c` and `hubs`, whose tsconfig.json is a tracked link to `one.json`
    (`files: []`, `../a`), or whose directory is one to `one/`, and the window retargets
    the link to `two.json` (`../b`) or `two/`: the members go from `a` to `b`, and git
    reports a change of the link alone. The link is a name of the hub, and the change
    keeps the full set, so `b` builds, `c` too
    (`test_a_member_a_retargeted_hub_link_drops_has_its_files_retired` retires a's
    files)."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "c"}, {"path": "hubs"}]}),
    )
    _write(tmp_path, "c/tsconfig.json", json.dumps({"include": ["."]}))
    for name, member in (("one", "a"), ("two", "b")):
        hub = f"hubs/{name}.json" if linked == "file" else f"{name}/tsconfig.json"
        _write(tmp_path, hub, json.dumps({"files": [], "references": [{"path": f"../{member}"}]}))
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["."]}))
    link, before, after = (
        ("hubs/tsconfig.json", "one.json", "two.json")
        if linked == "file"
        else ("hubs", "one", "two")
    )
    (tmp_path / link).symlink_to(before)
    assert discover_umbrella_projects(tmp_path) == ["c", "a"]
    (tmp_path / link).unlink()
    (tmp_path / link).symlink_to(after)
    members = discover_umbrella_projects(tmp_path)
    assert members == ["c", "b"]
    assert link in _MOD.umbrella_configs(tmp_path)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    out = _run("filter", tmp_path, link, "--umbrella", "--", *members)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == members


def test_a_reference_collapses_dot_dot_before_a_link_resolves(tmp_path: Path) -> None:
    """The root names `lnk/../x`, and `lnk` links to `deep/y`: tsc 5.9.3 `-b --verbose`
    builds `x`, the path with `..` collapsed, not `deep/x`, where the link leads."""
    _write(
        tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "lnk/../x"}]})
    )
    for project in ("x", "deep/x"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "deep/y").mkdir()
    (tmp_path / "lnk").symlink_to("deep/y")
    assert discover_umbrella_projects(tmp_path) == ["x"]


@pytest.mark.parametrize("linked", ["file", "directory", "outside"])
def test_a_hub_reached_by_a_link_reads_its_references_from_the_link(
    tmp_path: Path, linked: str
) -> None:
    """The root names `hubs`, a link to a hub that names `../a` from another depth (a file
    link to `../deep/x/one.json`, a directory link to `deep/one`), or from outside the
    checkout: tsc 5.9.3 `-b --verbose` reads the hub's references from the link's
    directory and builds `a`, not `deep/a` or nothing."""
    root, outside = tmp_path / "repo", tmp_path / "elsewhere/hub"
    _write(root, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "hubs"}]}))
    for project in ("a", "deep/a", "deep/x/a"):
        _write(root, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    hub, link, target = {
        "file": (root / "deep/x/one.json", root / "hubs/tsconfig.json", "../deep/x/one.json"),
        "directory": (root / "deep/one/tsconfig.json", root / "hubs", "deep/one"),
        "outside": (outside / "tsconfig.json", root / "hubs", str(outside)),
    }[linked]
    hub.parent.mkdir(parents=True, exist_ok=True)
    hub.write_text(json.dumps({"files": [], "references": [{"path": "../a"}]}))
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    assert discover_umbrella_projects(root) == ["a"]


@pytest.mark.parametrize("first", ["hubs", "deep/x/one.json"])
def test_a_hub_reached_by_two_paths_names_the_members_of_each(tmp_path: Path, first: str) -> None:
    """The root names `hubs`, whose tsconfig.json links to `../deep/x/one.json`, and
    `deep/x/one.json` itself; the hub names `../a`: tsc 5.9.3 `-b --verbose` builds `a`
    and `deep/a`, reading the hub's references from each directory it reached it from."""
    second = "deep/x/one.json" if first == "hubs" else "hubs"
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": first}, {"path": second}]}),
    )
    _write(tmp_path, "deep/x/one.json", json.dumps({"files": [], "references": [{"path": "../a"}]}))
    for project in ("a", "deep/a"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "hubs").mkdir()
    (tmp_path / "hubs/tsconfig.json").symlink_to("../deep/x/one.json")
    assert discover_umbrella_projects(tmp_path) == (
        ["a", "deep/a"] if first == "hubs" else ["deep/a", "a"]
    )


@pytest.mark.parametrize("first", ["hubs", "deep/x"])
def test_a_hub_reached_through_a_directory_link_and_by_its_own_path_names_both_members(
    tmp_path: Path, first: str
) -> None:
    """`hubs` links to `deep/x`, the root names `hubs` and `deep/x`, and the hub names
    `../a`: the two readings share the real config and the real directory, and tsc 5.9.3
    `-b --dry --verbose` still builds `a` and `deep/a`, in either order of the
    references, reading the hub's references from the path it reached the hub by."""
    second = "deep/x" if first == "hubs" else "hubs"
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": first}, {"path": second}]}),
    )
    _write(
        tmp_path,
        "deep/x/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "../a"}]}),
    )
    for project in ("a", "deep/a"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "hubs").symlink_to("deep/x")
    assert discover_umbrella_projects(tmp_path) == (
        ["a", "deep/a"] if first == "hubs" else ["deep/a", "a"]
    )


def test_a_member_two_hubs_name_is_listed_once(tmp_path: Path) -> None:
    """The root names the hubs `h1` and `h2`, and each names `../a` and its own member:
    `a` is one member, listed where the first hub named it."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "h1"}, {"path": "h2"}]}),
    )
    for hub, own in (("h1", "b"), ("h2", "c")):
        references = [{"path": "../a"}, {"path": f"../{own}"}]
        _write(
            tmp_path, f"{hub}/tsconfig.json", json.dumps({"files": [], "references": references})
        )
    for project in ("a", "b", "c"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    assert discover_umbrella_projects(tmp_path) == ["a", "b", "c"]


def test_a_directory_link_loop_in_a_hub_names_each_member_once(tmp_path: Path) -> None:
    """`hubs/sub` links to `.`, and the hub names `sub` and `../a`: tsc 5.9.3 reads the hub
    at `hubs`, `hubs/sub`, `hubs/sub/sub` and on until the kernel's link limit refuses the
    path (TS5083; 40 links on Linux, 32 on macOS), and builds `a` and `hubs/a`, the real
    directory each deeper `../a` names. Discovery reads the hub through the link a bounded
    number of times and names each member once, by the directory git tracks its files
    under; the link is one of the hub's names."""
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "hubs"}]}))
    _write(
        tmp_path,
        "hubs/tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "sub"}, {"path": "../a"}]}),
    )
    for project in ("a", "hubs/a"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "hubs/sub").symlink_to(".")
    assert sorted(discover_umbrella_projects(tmp_path)) == ["a", "hubs/a"]
    assert {"hubs/sub", "hubs/tsconfig.json"} <= _MOD.umbrella_configs(tmp_path)


def test_a_hub_per_project_names_each_projects_config(tmp_path: Path) -> None:
    """A solution layout of five hubs, each naming its project's `tsconfig.lib.json`, and
    no link: discovery lists every member."""
    projects = [f"p{i}" for i in range(5)]
    references = [{"path": p} for p in projects]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    for project in projects:
        hub = {"files": [], "include": [], "references": [{"path": "./tsconfig.lib.json"}]}
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps(hub))
        _write(tmp_path, f"{project}/tsconfig.lib.json", json.dumps({"include": ["src"]}))
    assert discover_umbrella_projects(tmp_path) == [f"{p}/tsconfig.lib.json" for p in projects]


def test_two_links_back_to_a_hub_end_its_reading(tmp_path: Path) -> None:
    """Two links back to the hub's own directory give 2^40 paths to it within the kernel's
    link limit, which tsc 5.9.3 does not finish walking: discovery reads a bounded number
    of them and ends, naming `a` and the `hubs/a` that `../a` names from a deeper reading,
    which the harness skips as a member the tree does not hold."""
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "hubs"}]}))
    references = [{"path": "s1"}, {"path": "s2"}, {"path": "../a"}]
    _write(tmp_path, "hubs/tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["."]}))
    for link in ("s1", "s2"):
        (tmp_path / "hubs" / link).symlink_to(".")
    assert sorted(discover_umbrella_projects(tmp_path)) == ["a", "hubs/a"]


def test_a_tree_past_its_bound_on_reached_configs_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each link back to the hub's own directory names the hub again at each depth, and two
    of them double the paths to it: a tree that reads more than `MAX_REACHED_CONFIGS`
    configs past the tracked tsconfig files fails, where a member list cut short would
    index too little."""
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": [{"path": "hubs"}]}))
    references = [{"path": "s1"}, {"path": "s2"}, {"path": "../a"}]
    _write(tmp_path, "hubs/tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["."]}))
    for link in ("s1", "s2"):
        (tmp_path / "hubs" / link).symlink_to(".")
    monkeypatch.setattr(_MOD, "MAX_REACHED_CONFIGS", 64)
    with pytest.raises(SystemExit, match="more than 64 configs"):
        discover_umbrella_projects(tmp_path)


def test_an_explicit_member_reached_through_a_directory_link_is_named_by_its_real_directory(
    tmp_path: Path,
) -> None:
    """The root names `hubs/build.json`, and `hubs` links to `one`: the member is
    `one/build.json`, the config at the path git tracks its files under, which the tree
    reads there, so its compiler file list, the documents scip-typescript emits for it,
    names `one/x.ts`, a tracked path."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "hubs/build.json"}, {"path": "c"}]}),
    )
    _write(tmp_path, "one/build.json", json.dumps({"include": ["."]}))
    _write(tmp_path, "one/x.ts", "export const x = 1;\n")
    _write(tmp_path, "c/tsconfig.json", json.dumps({"include": ["."]}))
    _write(tmp_path, "c/c.ts", "export const c = 1;\n")
    (tmp_path / "hubs").symlink_to("one")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert discover_umbrella_projects(tmp_path) == ["one/build.json", "c"]
    assert _MOD.load_tree(tmp_path).entry("one/build.json")["fileNames"] == ["one/x.ts"]


def _workspace(root: Path, packages: list[str]) -> None:
    """A pnpm workspace whose root tsconfig names `packages/a` alone, and `packages`, each a
    named package beside a tsconfig: discovery adds each as a member of its own."""
    _write(root, "pnpm-workspace.yaml", 'packages:\n  - "packages/*"\n')
    _write(root, "package.json", json.dumps({"name": "root", "private": True}))
    root_config = {"files": [], "references": [{"path": "packages/a"}]}
    _write(root, "tsconfig.json", json.dumps(root_config))
    for name in packages:
        _write(
            root, f"packages/{name}/package.json", json.dumps({"name": name, "version": "1.0.0"})
        )
        _write(root, f"packages/{name}/tsconfig.json", json.dumps({"include": ["."]}))
        _write(root, f"packages/{name}/{name}.ts", f"export const {name} = 1;\n")


@pytest.mark.parametrize("change", ["tsconfig-deleted", "tsconfig-added", "name-dropped", "edit"])
def test_a_window_that_adds_or_drops_a_workspace_member_keeps_the_full_set(
    tmp_path: Path, change: str
) -> None:
    """A workspace package is a member for its named `package.json` beside a
    `tsconfig.json`, which no umbrella config names: a window that deletes `b`'s tsconfig,
    adds `d`'s or drops `b`'s package name moves the member list, and the files of a member
    that went are compiled by no build, so every member at the head rebuilds. A window that
    edits `c`'s version moves none, and rebuilds `c` alone."""
    _workspace(tmp_path, ["a", "b", "c"])
    _write(tmp_path, "packages/d/package.json", json.dumps({"name": "d"}))
    _write(tmp_path, "packages/d/d.ts", "export const d = 1;\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    path, listed_as = {
        "tsconfig-deleted": ("packages/b/tsconfig.json", "--deleted-file-list"),
        "tsconfig-added": ("packages/d/tsconfig.json", "--changed-file-list"),
        "name-dropped": ("packages/b/package.json", "--changed-file-list"),
        "edit": ("packages/c/package.json", "--changed-file-list"),
    }[change]
    if change == "tsconfig-deleted":
        (tmp_path / path).unlink()
    elif change == "tsconfig-added":
        _write(tmp_path, path, json.dumps({"include": ["."]}))
    elif change == "name-dropped":
        _write(tmp_path, path, json.dumps({"version": "1.0.0"}))
    else:
        _write(tmp_path, path, json.dumps({"name": "c", "version": "1.0.1"}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "head")
    members = discover_umbrella_projects(tmp_path)
    assert _MOD.workspace_moved(tmp_path, base, [path]) is (change != "edit")
    out = _run(
        "filter", tmp_path, path, "--umbrella", "--base", base, "--", *members, listed_as=listed_as
    )
    assert out.returncode == 0, out.stderr
    selected = [p for p in out.stdout.decode().split("\0") if p]
    assert selected == (["packages/c"] if change == "edit" else members)


def test_a_deleted_member_selects_the_member_whose_file_list_holds_its_files(
    tmp_path: Path,
) -> None:
    """The root names `app`, `app/worker/build.json` and `lib`; `app` leaves `worker` out,
    and `lib` lists `../app/worker`. The window deletes the worker's config: its member
    compiles nothing at the head, and the merge keeps `app/worker/x.ts` from `lib`, whose
    file list holds it, so the filter rebuilds `lib` beside `app`, where the directory rule
    alone gives the file to `app`, which does not compile it."""
    references = [{"path": "app"}, {"path": "app/worker/build.json"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["."], "exclude": ["worker"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "app/worker/x.ts", "export const x = 1;\n")
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": [".", "../app/worker/**/*"]}))
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    members = ["app", "app/worker/build.json", "lib"]
    out = _run(
        "filter", tmp_path, "app/worker/build.json", "--", *members, listed_as="--deleted-file-list"
    )
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == members


def _color_projects(root: Path, app_files: list[str]) -> None:
    """The root names `app` and `lib`. `app` lists `app_files`, and `lib` lists blue.ts and
    `../app/x.ts`; each maps `@target` to its own color file, which x.ts imports, so
    tsc 5.9.3 `--traceResolution` resolves the import to red.ts under `app` and to blue.ts
    under `lib`."""
    references = [{"path": "app"}, {"path": "lib"}]
    _write(root, "tsconfig.json", json.dumps({"files": [], "references": references}))
    app = {"compilerOptions": {"paths": {"@target": ["./red.ts"]}}, "files": app_files}
    _write(root, "app/tsconfig.json", json.dumps(app))
    lib = {"compilerOptions": {"paths": {"@target": ["./blue.ts"]}}}
    _write(root, "lib/tsconfig.json", json.dumps({**lib, "files": ["blue.ts", "../app/x.ts"]}))
    _write(root, "app/keep.ts", "export const keep = 1;\n")
    _write(root, "app/red.ts", 'export const color = "red";\n')
    _write(root, "lib/blue.ts", 'export const color = "blue";\n')
    _write(root, "app/x.ts", 'import { color } from "@target";\nexport const x = color;\n')


def test_a_config_that_drops_a_file_selects_the_project_that_owns_it_now(tmp_path: Path) -> None:
    """`app` and `lib` both list `app/x.ts`, which `app` owns, as its directory holds it,
    and the window drops x.ts from app's `files`: `lib` owns it at the head, and its run
    alone gives the merge x.ts's document, its import resolved to blue.ts, so the filter
    rebuilds `lib` beside `app`, where the directory rule rebuilds `app` alone and the
    merge would keep the rows of x.ts that `app` compiled against red.ts. A window that
    edits lib's config gives `app` no file it did not own, and rebuilds `lib` alone."""
    _color_projects(tmp_path, ["keep.ts", "x.ts", "red.ts"])
    _commit(tmp_path, "base")
    _color_projects(tmp_path, ["keep.ts", "red.ts"])
    head = _commit(tmp_path, "app drops x.ts")
    assert _selected(tmp_path, ["app", "lib"], "app/tsconfig.json", base=f"{head}~1") == [
        "app",
        "lib",
    ]
    lib = json.loads((tmp_path / "lib/tsconfig.json").read_text())
    _write(tmp_path, "lib/tsconfig.json", json.dumps({**lib, "compilerOptions": {}}))
    head = _commit(tmp_path, "lib drops its alias")
    assert _selected(tmp_path, ["app", "lib"], "lib/tsconfig.json", base=f"{head}~1") == ["lib"]


def test_a_deleted_member_selects_the_project_that_owns_a_file_it_listed_elsewhere(
    tmp_path: Path,
) -> None:
    """`app` and `lib` both list `shared/s.ts`, which neither directory holds, so `app`
    owns it, its name first among holders of one depth. The window deletes app's config:
    `lib` owns s.ts at the head, so the filter rebuilds `lib` for it, though no member's
    directory holds s.ts and app's own directory holds no file `lib` lists."""
    references = [{"path": "app"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts", "../shared/s.ts"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"files": ["l.ts", "../shared/s.ts"]}))
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    _write(tmp_path, "shared/s.ts", "export const s = 1;\n")
    _commit(tmp_path, "base")
    (tmp_path / "app/tsconfig.json").unlink()
    head = _commit(tmp_path, "app's config goes")
    selected = _selected(
        tmp_path, ["app", "lib"], "app/tsconfig.json", base=f"{head}~1", deleted=True
    )
    assert selected == ["app", "lib"]


def test_a_config_that_drops_a_file_selects_no_project_whose_config_does_not_load(
    tmp_path: Path,
) -> None:
    """`lib`'s config names an option tsc 5.9.3 rejects (TS5025), and `app` lists
    `../lib/x.ts`: `app` owns x.ts while it lists it, an error-free holder before one
    scip-typescript refuses, though lib's directory holds the file. The window drops x.ts
    from app's `files`, and `lib` owns it at the head, but its run is known to fail, so
    the filter rebuilds `app` alone, and x.ts keeps its rows."""
    references = [{"path": "app"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts", "../lib/x.ts"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    lib = {"compilerOptions": {"strictt": True}, "files": ["x.ts"]}
    _write(tmp_path, "lib/tsconfig.json", json.dumps(lib))
    _write(tmp_path, "lib/x.ts", "export const x = 1;\n")
    _commit(tmp_path, "base")
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts"]}))
    head = _commit(tmp_path, "app drops x.ts")
    assert _selected(tmp_path, ["app", "lib"], "app/tsconfig.json", base=f"{head}~1") == ["app"]


def test_a_config_that_drops_a_reference_selects_the_project_that_owns_its_files_now(
    tmp_path: Path,
) -> None:
    """`web` references `core`, no member, which lists x.ts, and `lib` lists `../core/x.ts`
    too: `core` owns it, as its directory holds it, and web's run emits it. The window drops
    the reference, and `lib` owns x.ts at the head, though `web` comes after `lib` by name
    and its directory holds neither: the base names `core` among web's references, which
    the head does not, so the filter rebuilds `lib` for the files `core` owned. A window
    that edits web's config and keeps the reference rebuilds `web` alone."""
    references = [{"path": "web"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    web = {"files": ["w.ts"], "references": [{"path": "../core"}]}
    _write(tmp_path, "web/tsconfig.json", json.dumps(web))
    _write(tmp_path, "core/tsconfig.json", json.dumps({"files": ["x.ts"]}))
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"files": ["l.ts", "../core/x.ts"]}))
    for path in ("web/w.ts", "core/x.ts", "lib/l.ts"):
        _write(tmp_path, path, "export const v = 1;\n")
    _commit(tmp_path, "base")
    _write(tmp_path, "web/tsconfig.json", json.dumps({**web, "compilerOptions": {"strict": True}}))
    head = _commit(tmp_path, "web is strict")
    assert _selected(tmp_path, ["web", "lib"], "web/tsconfig.json", base=f"{head}~1") == ["web"]
    _write(tmp_path, "web/tsconfig.json", json.dumps({"files": ["w.ts"]}))
    head = _commit(tmp_path, "web drops core")
    selected = _selected(tmp_path, ["web", "lib"], "web/tsconfig.json", base=f"{head}~1")
    assert selected == ["web", "lib"]


def test_a_dropped_reference_selects_the_owners_of_the_files_its_base_closure_owned(
    tmp_path: Path,
) -> None:
    """`web` references `core/build.json`, which references `util`, and `library` lists
    `../util/u.ts`: `util` owns it, as its directory holds it. The window drops the
    reference from `web`: no reference reaches `core/build.json` at the head, so the tree
    does not hold it, and its references are read at the base, where `util` is one, so
    the filter rebuilds `library`, which owns u.ts at the head."""
    references = [{"path": "web"}, {"path": "library"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    web = {"files": ["w.ts"], "references": [{"path": "../core/build.json"}]}
    _write(tmp_path, "web/tsconfig.json", json.dumps(web))
    core = {"files": ["c.ts"], "references": [{"path": "../util"}]}
    _write(tmp_path, "core/build.json", json.dumps(core))
    _write(tmp_path, "util/tsconfig.json", json.dumps({"files": ["u.ts"]}))
    _write(tmp_path, "library/tsconfig.json", json.dumps({"files": ["l.ts", "../util/u.ts"]}))
    for path in ("web/w.ts", "core/c.ts", "util/u.ts", "library/l.ts"):
        _write(tmp_path, path, "export const v = 1;\n")
    _commit(tmp_path, "base")
    _write(tmp_path, "web/tsconfig.json", json.dumps({"files": ["w.ts"]}))
    head = _commit(tmp_path, "web drops core")
    selected = _selected(tmp_path, ["web", "library"], "web/tsconfig.json", base=f"{head}~1")
    assert selected == ["web", "library"]


@pytest.mark.parametrize("config", ["tools/tsconfig.json", "tools/scripts/lint/tsconfig.json"])
@pytest.mark.parametrize("deleted", [False, True], ids=["edited", "deleted"])
def test_a_config_no_build_reads_selects_no_project(
    tmp_path: Path, config: str, deleted: bool
) -> None:
    """The root names `app`, `bad`, whose config names an option tsc 5.9.3 rejects
    (TS5025), and `lib`, which lists `../e2e/lib/t.ts`, outside every directory. The window
    edits or deletes a tsconfig no reference or `extends` reaches: its project is in the
    ownership pool at neither end, so it owned no file at the base and gives none away,
    and the filter selects no member, where `bad`, an errored owner, and `lib`, the owner of
    a file outside its own directory, would rebuild for it."""
    references = [{"path": "app"}, {"path": "bad"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts"]}))
    bad = {"compilerOptions": {"strictt": True}, "files": ["b.ts"]}
    _write(tmp_path, "bad/tsconfig.json", json.dumps(bad))
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"files": ["l.ts", "../e2e/lib/t.ts"]}))
    _write(tmp_path, config, json.dumps({"include": ["."]}))
    for path in ("app/a.ts", "bad/b.ts", "lib/l.ts", "e2e/lib/t.ts", "tools/scripts/lint/x.ts"):
        _write(tmp_path, path, "export const v = 1;\n")
    _commit(tmp_path, "base")
    if deleted:
        (tmp_path / config).unlink()
    else:
        _write(tmp_path, config, json.dumps({"include": ["."], "compilerOptions": {}}))
    head = _commit(tmp_path, "a tool's config changes")
    members = ["app", "bad", "lib"]
    assert _selected(tmp_path, members, config, base=f"{head}~1", deleted=deleted) == []


def _e2e_packages(root: Path, p1_config: dict[str, Any]) -> list[str]:
    """`packages/p1`, `p2` and `p3`, each listing its own `src` and `e2e/<name>`, outside
    every package's directory, but `p1`, whose config is `p1_config`. `base.json` beside it
    includes `src` and `../../e2e/p2`, `packages/shared.json` includes the same below
    `${configDir}`, `@x/cfg/base.json` in an ignored node_modules the same from its own
    directory, and the root's `tsconfig.base.json` sets an option alone."""
    members = [f"packages/p{i}" for i in (1, 2, 3)]
    _write(
        root,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": m} for m in members]}),
    )
    for member in members:
        name = member.split("/")[1]
        _write(
            root, f"{member}/tsconfig.json", json.dumps({"include": ["src", f"../../e2e/{name}"]})
        )
        _write(root, f"{member}/src/i.ts", "export const i = 1;\n")
        _write(root, f"e2e/{name}/t.ts", "export const t = 1;\n")
    _write(root, "packages/p1/base.json", json.dumps({"include": ["src", "../../e2e/p2"]}))
    shared = {"include": ["${configDir}/src", "${configDir}/../../e2e/p2"]}
    _write(root, "packages/shared.json", json.dumps(shared))
    _write(root, "tsconfig.base.json", json.dumps({"compilerOptions": {"strict": True}}))
    _write(root, ".gitignore", "node_modules/\n")
    _write(root, "node_modules/@x/cfg/package.json", json.dumps({"name": "@x/cfg"}))
    installed = {"include": ["src", "../../../e2e/p2"]}
    _write(root, "node_modules/@x/cfg/base.json", json.dumps(installed))
    _write(root, "packages/p1/tsconfig.json", json.dumps(p1_config))
    return members


@pytest.mark.parametrize(
    ("base_config", "selected"),
    [
        # p1 named its own directories alone: no other file was its to give away
        ({"include": ["src", "../../e2e/p1"]}, ["packages/p1"]),
        # it listed e2e/p2 too, which it owned, its name first: `p2` owns it now
        ({"include": ["src", "../../e2e/p1", "../../e2e/p2"]}, ["packages/p1", "packages/p2"]),
        # its own include, beside an `extends` that names neither `files` nor `include`
        (
            {"extends": "../../tsconfig.base.json", "include": ["src", "../../e2e/p1"]},
            ["packages/p1"],
        ),
        # its include came from `base.json`, which names e2e/p2 from its own directory
        ({"extends": "./base.json"}, ["packages/p1", "packages/p2"]),
        # or from `shared.json`, whose entries resolve from p1's directory
        ({"extends": "../shared.json"}, ["packages/p1", "packages/p2"]),
        # an installed package's config gives its include from its own directory
        ({"extends": "@x/cfg/base.json"}, ["packages/p1", "packages/p2"]),
        # a package that is not installed gives nothing, as tsc builds without it (TS5083)
        (
            {"extends": "@x/tsconfig/base.json", "include": ["src", "../../e2e/p1"]},
            ["packages/p1"],
        ),
        # `linked`, a link to e2e/p2, lies in a directory it lists: its target counts
        ({"include": ["src", "linked"]}, ["packages/p1", "packages/p2"]),
    ],
    ids=[
        "own directories",
        "another's file",
        "own include beside an extends",
        "extended include",
        "extended include from configDir",
        "installed package extends",
        "missing package extends",
        "linked directory",
    ],
)
def test_a_changed_config_gives_away_only_files_its_base_config_could_list(
    tmp_path: Path, base_config: dict[str, Any], selected: list[str]
) -> None:
    """`p1`, `p2` and `p3` each list their own `e2e/<name>`, outside every package, and the
    window edits p1's config to name `src` and `../../e2e/p1` under `strict`. The base's
    config of `p1` is read, and its `extends` chain there: where they name files only
    below its own directories, the files `p2` and `p3` own outside theirs were never p1's,
    and the filter rebuilds `p1` alone; where they named e2e/p2, by its own include, by
    the include an extended config, a package's installed in node_modules among them,
    gives it, resolved from that config's directory or from p1's under `${configDir}`, or
    through a directory link to it, `p1` owned e2e/p2/t.ts, its name first, and `p2`
    rebuilds."""
    members = _e2e_packages(tmp_path, base_config)
    (tmp_path / "packages/p1/linked").symlink_to("../../e2e/p2")
    _commit(tmp_path, "base")
    head_config = {"compilerOptions": {"strict": True}, "include": ["src", "../../e2e/p1"]}
    _write(tmp_path, "packages/p1/tsconfig.json", json.dumps(head_config))
    head = _commit(tmp_path, "p1 names its own e2e directory")
    changed = "packages/p1/tsconfig.json"
    assert _selected(tmp_path, members, changed, base=f"{head}~1") == selected


@pytest.mark.parametrize("place", ["installed", "linked to a tracked directory"])
def test_an_extends_into_a_file_the_base_tree_does_not_hold_is_read_in_the_checkout(
    tmp_path: Path, place: str
) -> None:
    """`p1` extends `../../node_modules/@x/cfg/p1.json`, in an ignored node_modules: a file
    there, or one a link there leads to in the tracked `tooling/cfg`. The base tree holds
    no file at that path; the checkout's file stands in, as an installed package stays as
    it was without a lockfile change, and a tracked file a link leads to is read at the
    base. It includes `${configDir}/../../e2e/p2`, so tsc 5.9.3 lists e2e/p2/t.ts for `p1`
    at the base, and `p1` owned it, its name first. The window edits p1's include, and the
    tracked file too, which names e2e/p2 no longer: the filter rebuilds `p2`."""
    p1 = "../../node_modules/@x/cfg/p1.json"
    members = _e2e_packages(tmp_path, {"extends": p1})
    named = {"include": ["${configDir}/src", "${configDir}/../../e2e/p2"]}
    if place == "installed":
        _write(tmp_path, "node_modules/@x/cfg/p1.json", json.dumps(named))
    else:
        _write(tmp_path, "tooling/cfg/p1.json", json.dumps(named))
        (tmp_path / "node_modules/@x/cfg").rename(tmp_path / "node_modules/@x/old")
        (tmp_path / "node_modules/@x/cfg").symlink_to("../../tooling/cfg")
    _commit(tmp_path, "base")
    head_config = {"compilerOptions": {"strict": True}, "include": ["src", "../../e2e/p1"]}
    _write(tmp_path, "packages/p1/tsconfig.json", json.dumps(head_config))
    changed = ["packages/p1/tsconfig.json"]
    if place != "installed":
        _write(tmp_path, "tooling/cfg/p1.json", json.dumps({"include": ["${configDir}/src"]}))
        changed.append("tooling/cfg/p1.json")
    head = _commit(tmp_path, "p1 names its own e2e directory")
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"".join(os.fsencode(path) + b"\0" for path in changed))
    args = ["filter", "--checkout", str(tmp_path), "--changed-file-list", str(listed)]
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), *args, "--umbrella", "--base", f"{head}~1", "--", *members],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/p1", "packages/p2"]


def test_the_base_paths_of_a_config_are_each_listed_path_once(tmp_path: Path) -> None:
    """`files` names a.ts twice and sub/b.ts, and `include` names `sub` and `sub/deep`:
    the paths below which the base config lists files are a.ts, as tsc lists exactly the
    files `files` names, and `sub`, which holds the rest, each once, so a scan of the owned
    files reads each below them once."""
    spec = {"files": ["a.ts", "./a.ts", "sub/b.ts"], "include": ["sub", "sub/deep/**/*"]}
    _write(tmp_path, "app/tsconfig.json", json.dumps(spec))
    base = _commit(tmp_path, "base")
    configs = {"app": "app/tsconfig.json"}
    assert _MOD._listed_at(tmp_path, base, configs, configs) == {"app": ["app/a.ts", "app/sub"]}


def test_an_include_entry_reads_its_directory_up_to_a_star_or_a_question_mark(
    tmp_path: Path,
) -> None:
    """tsc 5.9.3 reads an `include` entry's directory up to its first `*` or `?`
    (`getIncludeBasePath`), and lists `x/[id]/a.ts` for `../x/[id]/**/*` and no file of
    `x/i`: a `[` or a `{` is no wildcard there, so the entry names `x/[id]`, and a
    `files` entry its directory."""
    spec = {"include": ["src", "../x/[id]/**/*", "../y/{a,b}/*.ts"], "files": ["../z/c.ts"]}
    _write(tmp_path, "pkg/tsconfig.json", json.dumps(spec))
    config = tmp_path / "pkg"
    assert _MOD._included_elsewhere(config, config / "tsconfig.json", tmp_path, {}) == [
        tmp_path / "x" / "[id]",
        tmp_path / "y" / "{a,b}",
        tmp_path / "z",
    ]


@pytest.mark.parametrize(
    "shape", ["large", "link out of the tree", "dangling link", "looping link", "syntax error"]
)
def test_a_base_config_that_is_not_read_gives_away_any_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """The base's `app/tsconfig.json` is past the read limit (3 MiB of whitespace), a link
    that leads out of the tree, to nothing or round in a loop, or a config whose syntax
    error (a missing comma) leaves no JSON, though tsc 5.9.3 reads what it parses of it
    (TS1005): its references there are unknown, and any project they named could have
    owned any file, so `taken_over` names every project of the pool, and reads no blob past
    the limit."""
    references = [{"path": "app"}, {"path": "lib"}]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"files": ["l.ts"]}))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    if shape == "large":
        _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts"]}) + " " * (3 << 20))
    elif shape == "syntax error":
        broken = '{"files": ["a.ts", "../shared/s.ts"] "compilerOptions": {}}'
        _write(tmp_path, "app/tsconfig.json", broken)
    else:
        target = {
            "link out of the tree": "../../outside/tsconfig.json",
            "dangling link": "missing.json",
            "looping link": "tsconfig.json",
        }[shape]
        (tmp_path / "app").mkdir(exist_ok=True)
        (tmp_path / "app/tsconfig.json").symlink_to(target)
    base = _commit(tmp_path, "base")
    (tmp_path / "app/tsconfig.json").unlink()
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["a.ts"], "compilerOptions": {}}))
    _commit(tmp_path, "head")
    read: list[int] = []
    blobs = _MOD._read_blobs

    def spy(checkout: Path, oids: list[bytes]) -> Any:
        for oid, data in blobs(checkout, oids):
            read.append(len(data))
            yield oid, data

    monkeypatch.setattr(_MOD, "_read_blobs", spy)
    tree = _MOD.load_tree(tmp_path)
    taken = _MOD.taken_over(tree, tmp_path, ["app", "lib"], ["app/tsconfig.json"], base)
    assert taken.projects == {"app", "lib"}
    assert all(size <= _MOD._BASE_CONFIG_LIMIT for size in read)


def _left_to_shared(
    root: Path, readable: bool = True, outside: bool = False, parsed: bool = True
) -> str:
    """`m1` references `shared`, whose config names an option tsc 5.9.3 rejects (TS5025),
    or misses a comma (TS1005), which the oracle cannot parse, and lists x.ts and s.ts; `app`
    lists `../shared/x.ts`, which it owns as an error-free holder, in a base config that is
    read, or not (a syntax error), until the window drops it. With `outside`, the
    repository lies in `root/repo`, and `shared` also lists `../../outside/o.ts`, a file
    beside it. The base commit."""
    repo = root / "repo" if outside else root
    references = [{"path": "app"}, {"path": "m1"}]
    _write(repo, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(repo, "m1/tsconfig.json", json.dumps({"references": [{"path": "../shared"}]}))
    _write(repo, "m1/m.ts", "export const m = 1;\n")
    shared = {"compilerOptions": {"strictt": True}, "include": ["."]}
    if outside:
        shared["include"] = [".", "../../outside"]
        _write(root, "outside/o.ts", "export const o = 1;\n")
    config = json.dumps(shared)
    _write(repo, "shared/tsconfig.json", config if parsed else config[:-1] + ' "x": 1}')
    _write(repo, "shared/x.ts", "export const x = 1;\n")
    _write(repo, "shared/s.ts", "export const s = 1;\n")
    _write(repo, "app/a.ts", "export const a = 1;\n")
    listed = json.dumps({"files": ["a.ts", "../shared/x.ts"]})
    _write(repo, "app/tsconfig.json", listed if readable else listed[:-1] + ' "x": 1}')
    base = _commit(repo, "base")
    _write(repo, "app/tsconfig.json", json.dumps({"files": ["a.ts"]}))
    _commit(repo, "app drops x.ts")
    return base


@pytest.mark.parametrize("shared", ["TS5025", "TS1005"])
@pytest.mark.parametrize("base", ["read", "none", "not read"])
def test_a_file_a_config_leaves_to_a_project_whose_config_does_not_load_is_refused(
    tmp_path: Path, base: str, shared: str
) -> None:
    """The window drops x.ts from app's config (`_left_to_shared`), which leaves it to
    `shared`: `shared` is not taken, as its run would fail, and x.ts, which no run then
    indexes, is refused, as a file of shared's list, or, where shared's config does not
    parse, one no list holds in shared's directory; s.ts, which app's config at the base
    did not list, is not. Without the base, or where app's config there is not read, app
    could have listed any file, and each file `shared` can own is."""
    at = _left_to_shared(tmp_path, readable=base != "not read", parsed=shared == "TS5025")
    tree = _MOD.load_tree(tmp_path)
    assert tree.entry("shared/tsconfig.json")["parsed"] == (shared == "TS5025")
    taken = _MOD.taken_over(
        tree, tmp_path, ["app", "m1"], ["app/tsconfig.json"], None if base == "none" else at
    )
    assert taken.projects == ({"app", "m1"} if base == "not read" else set())
    assert taken.refused == ({"shared/x.ts"} if base == "read" else {"shared/s.ts", "shared/x.ts"})


@pytest.mark.parametrize("linked", [False, True], ids=["regular", "linked"])
def test_a_file_the_target_of_a_linked_member_config_drops_goes_to_its_next_holder(
    tmp_path: Path, linked: bool
) -> None:
    """app and lib both list `../shared/x.ts`, app first, and the window drops x.ts from
    app's config. Where `app/tsconfig.json` is a link to `tsconfig.src.json` beside it, the
    window changes the target alone, which is a change of the member's config the link
    stands for: lib takes x.ts over, as with a regular config, and the filter runs both."""
    _write(tmp_path, "shared/x.ts", "export const x = 1;\n")
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"files": ["l.ts", "../shared/x.ts"]}))
    config = "app/tsconfig.src.json" if linked else "app/tsconfig.json"
    _write(tmp_path, config, json.dumps({"files": ["a.ts", "../shared/x.ts"]}))
    if linked:
        (tmp_path / "app/tsconfig.json").symlink_to("tsconfig.src.json")
    base = _commit(tmp_path, "base")
    _write(tmp_path, config, json.dumps({"files": ["a.ts"]}))
    _commit(tmp_path, "app drops x.ts")
    tree = _MOD.load_tree(tmp_path)
    taken = _MOD.taken_over(tree, tmp_path, ["app", "lib"], [config], base)
    assert taken.projects == {"lib"}
    out = _run("filter", tmp_path, config, "--base", base, "--", "app", "lib")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["app", "lib"]


def test_the_filter_writes_the_refused_files_the_checkout_holds(tmp_path: Path) -> None:
    """The window drops x.ts from app's config, which the base holds unread
    (`_left_to_shared`), and `shared` lists `../../outside/o.ts` too: the filter writes
    each tracked file `shared` owns to its refused list, and not o.ts, a file outside the
    checkout, which holds no row of the repository."""
    base = _left_to_shared(tmp_path, readable=False, outside=True)
    refused = tmp_path / "refused.txt"
    args = ["--base", base, "--refused-file-list", str(refused), "--", "app", "m1"]
    out = _run("filter", tmp_path / "repo", "app/tsconfig.json", *args)
    assert out.returncode == 0, out.stderr
    assert out.stdout == b"app\0m1\0"
    assert refused.read_bytes() == b"shared/s.ts\0shared/x.ts\0"


@pytest.mark.parametrize("config", ["none", "untracked"])
def test_a_file_a_config_leaves_to_a_member_the_tree_has_no_config_of_takes_that_member(
    tmp_path: Path, config: str
) -> None:
    """`app` lists `../gen/y.js`, which it owns, until the window drops it; `gen` has no
    tsconfig, so the harness indexes it through one it generates, or one git does not
    track: the tree holds no file list of it, and y.js, which no list holds at the head, is
    gen's to emit. The filter takes `gen` for it and selects it beside `app`, and refuses
    nothing."""
    app = {"compilerOptions": {"allowJs": True}, "files": ["a.ts", "../gen/y.js"]}
    _write(tmp_path, "app/tsconfig.json", json.dumps(app))
    _write(tmp_path, "app/a.ts", "export const a = 1;\n")
    _write(tmp_path, "gen/y.js", "export const y = 1;\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "app/tsconfig.json", json.dumps({**app, "files": ["a.ts"]}))
    _commit(tmp_path, "app drops y.js")
    if config == "untracked":
        _write(tmp_path, "gen/tsconfig.json", json.dumps({"include": ["."]}))
    tree = _MOD.load_tree(tmp_path)
    taken = _MOD.taken_over(tree, tmp_path, ["app", "gen"], ["app/tsconfig.json"], base)
    assert taken == _MOD.Takeover({"gen"}, set())
    refused = tmp_path / "refused.txt"
    args = ["--base", base, "--refused-file-list", str(refused), "--", "app", "gen"]
    out = _run("filter", tmp_path, "app/tsconfig.json", *args)
    assert out.returncode == 0, out.stderr
    assert out.stdout == b"app\0gen\0"
    assert refused.read_bytes() == b""


def test_the_directories_a_commit_holds_are_read_as_paths(tmp_path: Path) -> None:
    """`_trees_at` reads each name as a path from the root: `:!y`, git's pathspec magic, is
    the directory it names, as is one holding a carriage return inside it, and the root is
    one. A link to a directory, a file and a name the commit holds nothing at, as a member
    directory a window adds, are none. A name the batch input cannot carry, one holding a
    newline or ending in a carriage return, which git strips before the newline, counts as
    held, held or not."""
    for directory in ("d", ":!y", "cr\r", "m\rid", "a\nb"):
        _write(tmp_path, f"{directory}/a.ts", "export const a = 1;\n")
    (tmp_path / "l").symlink_to("d")
    _write(tmp_path, "f", "f\n")
    base = _commit(tmp_path, "base")
    names = [".", "d", ":!y", "cr\r", "m\rid", "n\rx", "a\nb", "new\nname", "l", "f", "added"]
    held = {".", "d", ":!y", "cr\r", "m\rid", "a\nb", "new\nname"}
    assert _MOD._trees_at(tmp_path, base, names) == held


def test_a_config_name_ending_in_a_carriage_return_is_not_read_at_the_base(
    tmp_path: Path,
) -> None:
    """git strips a carriage return before the newline that ends a batch line, so
    `<base>:x.json\r` would read `x.json`: `_followed_at` leaves such a name unread, as one
    holding a newline."""
    _write(tmp_path, "x.json", "{}\n")
    base = _commit(tmp_path, "base")
    found, unread = _MOD._followed_at(tmp_path, base, ["x.json", "x.json\r", "a\nb"])
    assert (sorted(found), unread) == (["x.json"], {"x.json\r", "a\nb"})


@pytest.mark.parametrize("member", ["gen", "deep/app/build.json"])
def test_a_member_config_the_base_lacks_may_have_listed_any_file(
    tmp_path: Path, member: str
) -> None:
    """At the base the member's config is on disk, untracked: `gen/tsconfig.json`, which a
    reference names, or `deep/app/build.json`, a member named by its config, both read
    there; it lists `lib/q.ts` before `a`, whose `include` lists it too, as the more
    specific holder. The window commits the config, listing its own file alone, and `a`
    owns q.ts: the base's tree is unknown, so the config may have listed any file, as one
    the base holds unread, and the window takes `a`."""
    directory = str(Path(member).parent) if member.endswith(".json") else member
    up = "../" * (directory.count("/") + 1)
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": [".", "../lib"]}))
    _write(tmp_path, "a/a.ts", "export const a = 1;\n")
    _write(tmp_path, f"{directory}/g.ts", "export const g = 1;\n")
    _write(tmp_path, "lib/q.ts", "export const q = 1;\n")
    config = member if member.endswith(".json") else f"{member}/tsconfig.json"
    projects = ["a", member]
    if member == "gen":
        references = [{"path": "./a"}, {"path": "./gen"}]
        _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    base = _commit(tmp_path, "base")
    _write(tmp_path, config, json.dumps({"include": [".", f"{up}lib"]}))
    at_base = _MOD.load_tree(tmp_path, _MOD._explicit_configs(projects))
    assert _MOD.ownership_of(at_base, tmp_path, projects)["lib/q.ts"] == member
    _write(tmp_path, config, json.dumps({"files": ["g.ts"]}))
    _commit(tmp_path, "the config is committed")
    tree = _MOD.load_tree(tmp_path, _MOD._explicit_configs(projects))
    taken = _MOD.taken_over(tree, tmp_path, projects, [config], base)
    assert taken == _MOD.Takeover({"a"}, set())


def test_a_window_that_drops_a_workspace_member_through_a_manifest_link_keeps_the_full_set(
    tmp_path: Path,
) -> None:
    """`packages/b/package.json` is a tracked link to `shared/b.json`, and the window drops
    the package name there: git reports the link's target alone, which names `b`'s
    manifest (`manifest_links`), and `b` is no member then, so every member rebuilds."""
    _workspace(tmp_path, ["a"])
    _write(tmp_path, "shared/b.json", json.dumps({"name": "b"}))
    _write(tmp_path, "packages/b/tsconfig.json", json.dumps({"include": ["."]}))
    _write(tmp_path, "packages/b/b.ts", "export const b = 1;\n")
    (tmp_path / "packages/b/package.json").symlink_to("../../shared/b.json")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    assert "packages/b" in discover_umbrella_projects(tmp_path)
    _write(tmp_path, "shared/b.json", json.dumps({"version": "1.0.0"}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "head")
    members = discover_umbrella_projects(tmp_path)
    assert "packages/b" not in members
    out = _run("filter", tmp_path, "shared/b.json", "--umbrella", "--base", base, "--", *members)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == members


@pytest.mark.parametrize("change", ["moved", "added-beside"])
def test_a_file_that_moves_a_covered_member_keeps_the_full_set(tmp_path: Path, change: str) -> None:
    """The root's include covers `packages/*/src`, which makes `a` and `b` members. Moving
    a's one source out of `src` leaves `a` sharing no file with the root, so the member
    list moves, and the filter and the config check both count it (`covered_moved`). A file
    added beside b's covered source moves none."""
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["packages/*/src/**/*.ts"]}))
    for name in "ab":
        _write(tmp_path, f"packages/{name}/tsconfig.json", json.dumps({"include": ["src", "test"]}))
        _write(tmp_path, f"packages/{name}/src/index.ts", f"export const {name} = 1;\n")
        _write(tmp_path, f"packages/{name}/test/x.test.ts", "export const t = 1;\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    assert discover_umbrella_projects(tmp_path) == ["packages/a", "packages/b", "."]
    if change == "moved":
        (tmp_path / "packages/a/lib").mkdir()
        _git(tmp_path, "mv", "packages/a/src/index.ts", "packages/a/lib/index.ts")
        edited, deleted = ["packages/a/lib/index.ts"], ["packages/a/src/index.ts"]
    else:
        _write(tmp_path, "packages/b/src/more.ts", "export const m = 1;\n")
        edited, deleted = ["packages/b/src/more.ts"], []
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "head")
    members = discover_umbrella_projects(tmp_path)
    tree = _MOD.load_tree(tmp_path)
    assert _MOD.covered_moved(tree, tmp_path, base, edited, deleted) is (change == "moved")
    lists = {"--changed-file-list": edited, "--deleted-file-list": deleted}
    argv = ["--checkout", str(tmp_path), "--base", base]
    for flag, paths in lists.items():
        listed = tmp_path / f"{flag}.txt"
        listed.write_bytes(b"".join(os.fsencode(p) + b"\0" for p in paths))
        argv += [flag, str(listed)]
    config = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--discovered", *argv, "--", *members],
        capture_output=True,
    )
    assert config.returncode == (0 if change == "moved" else 1), config.stderr
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "filter", "--umbrella", *argv, "--", *members],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr
    selected = [p for p in out.stdout.decode().split("\0") if p]
    # the root's own member owns every path by its directory, as it does without the rule
    assert selected == (members if change == "moved" else ["packages/b", "."])


def test_a_member_config_that_is_a_link_is_the_member_by_its_own_name(tmp_path: Path) -> None:
    """The root names `a/tsconfig.build.json`, a tracked link to `../shared/one.json`
    (`include: ["."]`): tsc 5.9.3 builds `a/tsconfig.build.json` and compiles a's files,
    not shared's. A retarget of the link changes its name alone, which the member owns."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "a/tsconfig.build.json"}]}),
    )
    _write(tmp_path, "shared/one.json", json.dumps({"include": ["."]}))
    _write(tmp_path, "a/a.ts", "export const a = 1;\n")
    (tmp_path / "a/tsconfig.build.json").symlink_to("../shared/one.json")
    members = discover_umbrella_projects(tmp_path)
    assert members == ["a/tsconfig.build.json"]
    assert select_projects_for_delta(members, ["a/tsconfig.build.json"]) == members


def test_a_root_tsconfig_that_is_a_link_names_members_from_the_root(tmp_path: Path) -> None:
    """tsconfig.json links to `configs/root.json`, which names `a`: tsc 5.9.3 reads the
    references from the root, where it reached the config, and builds `a`."""
    _write(tmp_path, "configs/root.json", json.dumps({"files": [], "references": [{"path": "a"}]}))
    for project in ("a", "configs/a"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "tsconfig.json").symlink_to("configs/root.json")
    assert discover_umbrella_projects(tmp_path) == ["a"]
    assert _MOD.umbrella_configs(tmp_path) == {"tsconfig.json", "configs/root.json"}


def test_a_reference_that_is_a_link_loop_is_a_project_the_harness_skips(tmp_path: Path) -> None:
    """The root names `loop`, a link to itself, and `a`: tsc 5.9.3 reports the loop and
    builds `a`; discovery names both, as it names a missing directory, and does not
    raise."""
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"files": [], "references": [{"path": "loop"}, {"path": "a"}]}),
    )
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["."]}))
    (tmp_path / "loop").symlink_to("loop")
    assert discover_umbrella_projects(tmp_path) == ["loop", "a"]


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


def test_a_package_json_above_a_member_selects_it_where_it_is_nearest_at_either_end() -> None:
    """`org/package.json` is the nearest one to the members' directories unless the head
    holds one nearer (`manifests`). One nearer that the window edits or adds selects the
    member itself, and so does one it deletes, which was nearest at the base. A manifest
    beside a member's directory, or one a member's own directory shadows, selects none."""
    projects = ["org/pkg/app", "org/pkg/web/tsconfig.build.json", "lib"]
    org = ["org/pkg/app", "org/pkg/web/tsconfig.build.json"]
    for changed, manifests, selected in (
        (["org/package.json"], set(), org),
        (["org/package.json"], {"org/pkg/package.json"}, []),
        (["org/package.json"], {"org/pkg/app/package.json"}, org[1:]),
        (["org/pkg/package.json"], {"org/pkg/package.json"}, org),
        (["org/pkg/package.json"], set(), org),  # deleted
        (["org/package.json", "org/pkg/package.json"], {"org/pkg/package.json"}, org),
        (["org/pk/package.json"], set(), []),
        (["org/pkg/application/package.json"], set(), []),
        (["lib/package.json"], set(), ["lib"]),
    ):
        found = select_projects_for_delta(projects, changed, manifests=frozenset(manifests))
        assert found == selected, (changed, manifests)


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


def test_a_window_that_removes_a_member_selects_the_members_its_files_fall_to() -> None:
    """The window deletes `app/worker/build.json`, a member's own config, and the member is
    not in the tree then: its files are those of the most specific members in the tree
    whose directory holds `app/worker`, `app` and not the root-level `tsconfig.app.json`,
    and those rebuild for it. A sibling config left in `app/worker` holds the files
    itself, so `app` stays out; so it does when the member is still in the tree."""
    projects = ["tsconfig.app.json", "app", "app/worker/build.json", "lib"]
    deleted = ["app/worker/build.json"]
    missing = frozenset({"app/worker/build.json"})
    assert select_projects_for_delta(projects, deleted, missing=missing) == [
        "app",
        "app/worker/build.json",
    ]
    assert select_projects_for_delta(projects, deleted) == ["app/worker/build.json"]
    beside = [*projects, "app/worker/test.json"]
    assert select_projects_for_delta(beside, deleted, missing=missing) == [
        "app/worker/build.json",
        "app/worker/test.json",
    ]


def test_the_filter_reads_which_members_the_tree_holds(tmp_path: Path) -> None:
    """`filter --checkout` reads a member the checkout does not hold as removed."""
    _write(tmp_path, "app/tsconfig.json", json.dumps({"files": ["worker/w.ts"]}))
    _write(tmp_path, "app/worker/w.ts", "export {}\n")
    (tmp_path / "deleted").write_bytes(b"app/worker/build.json\0")
    argv = [sys.executable, str(_SCRIPT), "filter", "--checkout", str(tmp_path)]
    argv += ["--deleted-file-list", str(tmp_path / "deleted"), "--", "app", "app/worker/build.json"]
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    out = subprocess.run(argv, check=True, capture_output=True)
    assert out.stdout == b"app\0app/worker/build.json\0"


def test_a_deleted_or_added_file_names_the_files_of_its_name_beside_it(tmp_path: Path) -> None:
    """tsc 5.9.3 `--showConfig` over `src` with `allowJs` leaves view.d.ts and view.js out
    beside view.ts and lists them once view.ts is deleted, and adding `lib/view.ts` drops
    `lib/view.tsx`. Every TypeScript file of the name in that directory is listed, of any
    suffix, and none in another directory or of another name; `same-name` reads the added
    and the deleted files and leaves out the ones the window changed."""
    tracked = [
        "src/view.tsx",
        "src/view.d.ts",
        "src/view.js",
        "src/view.MTS",
        "src/view.css",
        "src/views.ts",
        "src/view.test.ts",
        "lib/view.tsx",
        "view.tsx",
    ]
    assert _MOD.same_name_files(["src/view.ts", "src/view.css.map"], tracked) == [
        "src/view.tsx",
        "src/view.d.ts",
        "src/view.js",
        "src/view.MTS",
    ]
    assert _MOD.same_name_files(["src/view.d.ts"], ["src/view.ts"]) == ["src/view.ts"]
    # `.d` belongs to a declaration's lower-case suffix alone: each pair is named `view.d`
    # or `view.D`
    assert _MOD.same_name_files(["src/view.d.tsx"], ["src/view.d.d.ts", "src/view.ts"]) == [
        "src/view.d.d.ts"
    ]
    assert _MOD.same_name_files(["src/view.D.ts"], ["src/view.D.tsx", "src/view.tsx"]) == [
        "src/view.D.tsx"
    ]
    lists = {
        "changed": ["src/view.js", "lib/view.ts"],
        "added": ["lib/view.ts"],
        "deleted": ["src/view.ts"],
        "tracked": tracked,
    }
    argv = [sys.executable, str(_SCRIPT), "same-name"]
    for name, paths in lists.items():
        (tmp_path / name).write_bytes(b"".join(p.encode() + b"\0" for p in paths))
        argv += [f"--{name}-file-list", str(tmp_path / name)]
    out = subprocess.run(argv, check=True, capture_output=True)
    assert out.stdout == b"src/view.tsx\0src/view.d.ts\0src/view.MTS\0lib/view.tsx\0"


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


def test_a_reference_written_with_backslashes_names_the_project_tsc_builds(
    tmp_path: Path,
) -> None:
    """The root references `app` and `./lib`, and `app` references `../config`, whose
    project holds `app/consumer.ts`, both references written with backslashes: tsc 5.9.3
    `-b --dry --verbose` reads a backslash as a `/` and builds `config`, `app` and `lib`.
    Discovery names `lib`, and the plan runs `config` for `app`."""
    root = {"files": [], "references": [{"path": "app"}, {"path": ".\\lib"}]}
    _write(tmp_path, "tsconfig.json", json.dumps(root))
    app = {"files": ["main.ts"], "references": [{"path": "..\\config"}]}
    _write(tmp_path, "app/tsconfig.json", json.dumps(app))
    _write(tmp_path, "config/tsconfig.json", json.dumps({"files": ["../app/consumer.ts"]}))
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": ["src"]}))
    members = discover_umbrella_projects(tmp_path)
    assert members == ["app", "lib"]
    runs, merge = plan_project_runs(tmp_path, ["app"], members)
    assert [(run.target, run.drop_references) for run in runs] == [
        (str(tmp_path / "config"), False),
        ("app", True),
    ]
    assert merge == [(0, "app"), (1, "app")]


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


def test_the_configs_a_tracked_tsconfig_extends_skip_one_whose_extends_is_no_name(
    tmp_path: Path,
) -> None:
    """Every tracked tsconfig's chain counts, at any depth; an `extends` that is neither
    a name nor a list of names, which TypeScript rejects, adds nothing and breaks none."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "./config/a.json"}))
    _write(tmp_path, "config/a.json", json.dumps({"extends": "./b.json"}))
    _write(tmp_path, "config/b.json", "{}")
    _write(tmp_path, "pkgs/x/tsconfig.build.json", json.dumps({"extends": ["../../c.json", 1]}))
    _write(tmp_path, "c.json", "{}")
    _write(tmp_path, "pkgs/y/tsconfig.json", json.dumps({"extends": True}))
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert _MOD.extended_configs(tmp_path).names == {"config/a.json", "config/b.json", "c.json"}


def test_a_config_a_reference_or_a_project_names_counts_with_what_it_extends(
    tmp_path: Path,
) -> None:
    """The root references `app/project.json`, which references `../lib` and extends
    `./base.json`, and the pass also indexes `tools/proj.json`, which no tsconfig names:
    each config the indexer reads a project through counts, as does each config it
    extends, and so does a referenced config the checkout lacks. A referenced
    `tsconfig.json`, and the config of a project the pass indexes, is a config change by
    its name already, which selects its member alone, so it is not listed."""
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": ["app/project.json"]}))
    app = {"extends": "./base.json", "references": [{"path": "../lib"}, {"path": "../gone.json"}]}
    _write(tmp_path, "app/project.json", json.dumps(app))
    _write(tmp_path, "app/base.json", "{}")
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"extends": "../lib.json"}))
    _write(tmp_path, "lib.json", "{}")
    _write(tmp_path, "tools/proj.json", json.dumps({"extends": "./tools-base.json"}))
    _write(tmp_path, "tools/tools-base.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _MOD.extended_configs(tmp_path, ["tools/proj.json"]).names == {
        "app/project.json",
        "app/base.json",
        "gone.json",
        "lib.json",
        "tools/tools-base.json",
    }
    assert "tools/proj.json" not in _MOD.extended_configs(tmp_path).names
    listed = tmp_path / "changed.txt"
    for changed in (b"tools/tools-base.json", b"tools/proj.json"):
        listed.write_bytes(changed + b"\0")
        out = subprocess.run(
            [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
            + ["--changed-file-list", str(listed), "--", "tools/proj.json"],
            capture_output=True,
        )
        assert out.returncode == 0, (changed, out.stderr)


def test_a_tracked_config_that_is_a_link_counts_the_file_it_names(tmp_path: Path) -> None:
    """tsconfig.json is a tracked link to `project.json`, which TypeScript 5.9.3 reads
    through it (`tsc --showConfig`): a window that moves only an alias there names
    `project.json` alone, and changes a config."""
    aliases = {"compilerOptions": {"paths": {"@t": ["./red.ts"]}}, "files": ["consumer.ts"]}
    _write(tmp_path, "project.json", json.dumps(aliases))
    (tmp_path / "tsconfig.json").symlink_to("project.json")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _MOD.extended_configs(tmp_path).names == {"project.json"}
    assert _run("has-config", tmp_path, "project.json").returncode == 0


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_a_tsconfig_a_members_references_reach_outside_it_rebuilds_every_member(
    tmp_path: Path, sep: str
) -> None:
    """The root references `app` and `lib`, and `app` references `../config` and `../lib`.
    `config`'s project holds `app/consumer.ts` and both targets of its alias, whose import
    TypeScript 5.9.3 resolves by that project's alias (`tsc --traceResolution`), and the
    merge keeps its documents for `app`, which does not own `config`. A window that moves
    only that alias rebuilds every member, and so does one that changes `lib`'s
    tsconfig.json: the merge keeps `lib`'s documents for `app` while its files reach into
    `app`, before the change or after it. One that changes `app`'s, which only the root
    references, selects `app` alone. TypeScript reads a backslash in a reference as a
    `/`."""
    root = {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
    _write(tmp_path, "tsconfig.json", json.dumps(root))
    references = [{"path": f"..{sep}config"}, {"path": f"..{sep}lib"}]
    app = {"files": ["main.ts"], "references": references}
    _write(tmp_path, "app/tsconfig.json", json.dumps(app))
    aliases = {"baseUrl": "../app", "paths": {"@t": ["./red.ts"]}}
    files = ["../app/consumer.ts", "../app/red.ts", "../app/blue.ts"]
    config = {"compilerOptions": aliases, "files": files}
    _write(tmp_path, "config/tsconfig.json", json.dumps(config))
    _write(tmp_path, "lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    projects = ["app", "lib"]
    for changed, selected in (
        ("config/tsconfig.json", projects),
        ("lib/tsconfig.json", projects),
        ("app/tsconfig.json", ["app"]),
    ):
        out = _run("filter", tmp_path, changed, "--", *projects)
        assert out.stdout == b"".join(os.fsencode(p) + b"\0" for p in selected), changed


def test_the_config_walk_reads_each_config_once_however_many_members_reach_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 members in a chain, each referencing the next: the references of every member
    reach each config after its own, and each tsconfig.json but the first counts, yet the
    walk reads and names each config once."""
    members = [f"m{i}" for i in range(200)]
    root = {"files": [], "references": [{"path": member} for member in members]}
    _write(tmp_path, "tsconfig.json", json.dumps(root))
    for member, after in zip(members, [*members[1:], None], strict=True):
        references = [{"path": f"../{after}"}] if after else []
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"references": references}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")

    def recording(function: Any, paths: list[Path]) -> Any:
        def call(path: Path, *args: Any) -> Any:
            paths.append(path)
            return function(path, *args)

        return call

    calls: dict[str, list[Path]] = {"load_tsconfig": [], "_reported_names": []}
    for name, paths in calls.items():
        monkeypatch.setattr(_MOD, name, recording(getattr(_MOD, name), paths))
    extended = _MOD.extended_configs(tmp_path, members)
    assert extended.names == {f"{member}/tsconfig.json" for member in members[1:]}
    for name, paths in calls.items():
        assert len(paths) == len(set(paths)) == len(members) + 1, name


@pytest.mark.parametrize("path", ["packages/a/src/index.TS", "packages/a/src/x.Mjs"])
def test_the_project_filter_reads_a_typescript_suffix_in_any_case(path: str) -> None:
    assert _MOD.select_projects_for_delta(["packages/a", "packages/b"], [path]) == ["packages/a"]


def test_a_jsconfig_and_the_configs_it_extends_count_as_configs(tmp_path: Path) -> None:
    """scip-typescript reads a project named by its jsconfig.json, and TypeScript resolves
    its imports through it as through a tsconfig."""
    _write(tmp_path, "web/jsconfig.json", json.dumps({"extends": "../config/js.json"}))
    _write(tmp_path, "config/js.json", "{}")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert _MOD.is_project_config_change("web/jsconfig.json")
    assert _MOD.is_project_config_change("web/jsconfig.app.json")
    assert not _MOD.is_project_config_change("web/config.json")
    assert _MOD.extended_configs(tmp_path).names == {"config/js.json"}


@pytest.mark.parametrize("extends", [True, False], ids=["extended", "read-by-none"])
def test_a_root_jsconfig_selects_every_member_whose_resolution_it_reaches(
    tmp_path: Path, extends: bool
) -> None:
    """An umbrella's root jsconfig.json holds a `paths` alias. TypeScript reads a project
    through its tsconfig.json alone (tsc 5.9.3 `-p` on a directory holding only a
    jsconfig.json finds no project), so the root jsconfig.json reaches a member only
    through an `extends` entry or a reference. When `app` extends it, tsc's `--showConfig`
    for `app` holds the alias, and the walk lists it as a config `app` extends: a change
    to it keeps the full set, as a shared root tsconfig does. When no config reads it, no
    member's resolution holds the alias and the change selects none."""
    projects = ["packages/app", "packages/lib"]
    references = [{"path": project} for project in projects]
    _write(tmp_path, "tsconfig.json", json.dumps({"files": [], "references": references}))
    _write(
        tmp_path,
        "jsconfig.json",
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@x": ["shared/one.ts"]}}}),
    )
    app = {"include": ["src"], **({"extends": "../../jsconfig.json"} if extends else {})}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(app))
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path, projects)
    assert ("jsconfig.json" in extended.names) is extends
    selected = select_projects_for_delta(projects, ["jsconfig.json"], extended)
    assert selected == (projects if extends else [])


@pytest.mark.parametrize("spec", ["./config/base.json", "./config/base"])
def test_a_config_a_tsconfig_still_extends_after_it_was_deleted_counts(
    tmp_path: Path, spec: str
) -> None:
    """The window deletes the base config and leaves the extends entry that names it: the
    paths the entry could name count, so the deletion changes a config."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": spec}))
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert "config/base.json" in _MOD.extended_configs(tmp_path).names
    deleted = tmp_path / "deleted.txt"
    deleted.write_bytes(b"config/base.json\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--deleted-file-list", str(deleted)],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.mark.parametrize(
    ("spec", "links", "retarget"),
    [
        # the extended config is a link; the commit points it at another file
        (
            "./config/aliases.json",
            {"config/aliases.json": "real.json"},
            ("config/aliases.json", "other.json"),
        ),
        # a link to a link; the commit retargets the second
        (
            "./config/aliases.json",
            {"config/aliases.json": "hop.json", "config/hop.json": "real.json"},
            ("config/hop.json", "other.json"),
        ),
        # a directory on the way is a link; the commit points it at another directory
        ("./shared/real.json", {"shared": "config"}, ("shared", "config-b")),
    ],
)
def test_a_commit_that_only_retargets_a_link_an_extends_passes_changes_a_config(
    tmp_path: Path, spec: str, links: dict[str, str], retarget: tuple[str, str]
) -> None:
    """Git reports a retargeted link under the link's own name, not the file it resolves
    to: each link the extends chain passes counts as a config, so the window that only
    retargets one rebuilds every member, as a change to the config does."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": spec}))
    for directory in ("config", "config-b"):
        for name in ("real.json", "other.json"):
            _write(tmp_path, f"{directory}/{name}", "{}")
    for name, target in links.items():
        (tmp_path / name).symlink_to(target)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    name, target = retarget
    (tmp_path / name).unlink()
    (tmp_path / name).symlink_to(target)
    _git(tmp_path, "commit", "-qam", "retarget")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == [name]
    extended = _MOD.extended_configs(tmp_path)
    projects = ["packages/a", "packages/b"]
    assert select_projects_for_delta(projects, changed, extended) == projects
    assert select_projects_for_delta(projects, changed) == []


@pytest.mark.parametrize("edit", ["aliases", "field"])
def test_a_workspace_package_an_extends_names_counts_the_config_its_manifest_names(
    tmp_path: Path, edit: str
) -> None:
    """A bare `extends` names a workspace package, linked under node_modules, whose
    `package.json` names its config in its `tsconfig` field: TypeScript reads that file,
    not the package's tsconfig.json. A window that edits only its path aliases, or points
    the field at another file, rebuilds every member, as a change to the config does."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": "@org/config"}))
    manifest = {"name": "@org/config", "tsconfig": "settings.json"}
    _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    aliases = {"compilerOptions": {"paths": {"@app/*": ["src/*"]}}}
    _write(tmp_path, "packages/config/settings.json", json.dumps(aliases))
    _write(tmp_path, "packages/config/strict.json", "{}")
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    if edit == "aliases":
        aliases["compilerOptions"]["paths"] = {"@app/*": ["lib/*"]}
        _write(tmp_path, "packages/config/settings.json", json.dumps(aliases))
    else:
        manifest["tsconfig"] = "strict.json"
        _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    _git(tmp_path, "commit", "-qam", edit)
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == [f"packages/config/{'settings' if edit == 'aliases' else 'package'}.json"]
    extended = _MOD.extended_configs(tmp_path)
    assert set(changed) <= extended.names
    projects = ["apps/web", "apps/admin"]
    assert select_projects_for_delta(projects, changed, extended) == projects


@pytest.mark.parametrize(
    ("spec", "exports", "config"),
    [
        ("@org/config/base", {"./base": "./tsconfig.base.json"}, "tsconfig.base.json"),
        ("@org/config", {"types": "./index.d.ts", "default": "./settings.json"}, "settings.json"),
        ("@org/config/strict", {"./*": "./configs/*.json"}, "configs/strict.json"),
        (
            "@org/config/tsconfig/base",
            {"./*": "./dist/*", "./tsconfig/*": "./tsconfig/*.json"},
            "tsconfig/base.json",
        ),
        # the star brings the subpath's ending, which says whether it names a config
        ("@org/config/base.json", {"./*": "./*"}, "base.json"),
        ("@org/config/base.js", {"./*": "./*"}, "base.json"),
        # a folder key maps the rest of the subpath under its target
        ("@org/config/base.json", {"./": "./"}, "base.json"),
        ("@org/config/c/base.json", {"./c/": "./cfgs/", "./*": "./*"}, "cfgs/base.json"),
    ],
    ids=[
        "subpath",
        "conditions",
        "pattern",
        "longest-pattern",
        "star-json",
        "star-js",
        "folder",
        "longest-folder",
    ],
)
def test_a_workspace_package_an_extends_names_resolves_through_its_exports(
    tmp_path: Path, spec: str, exports: dict[str, str], config: str
) -> None:
    """TypeScript resolves a package `extends` through the package's `exports` when it has
    one, under any condition, and reads no `tsconfig` field then: a window that edits only
    the path aliases of the exported config rebuilds every member."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": spec}))
    manifest = {"name": "@org/config", "exports": exports, "tsconfig": "unread.json"}
    _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/config/unread.json", "{}")
    _write(tmp_path, "packages/config/index.d.ts", "export {};\n")  # not a config
    _write(tmp_path, "packages/config/dist/tsconfig/base", "{}")  # what `./*` maps it to
    aliases = {"compilerOptions": {"paths": {"@app/*": ["src/*"]}}}
    _write(tmp_path, f"packages/config/{config}", json.dumps(aliases))
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    aliases["compilerOptions"]["paths"] = {"@app/*": ["lib/*"]}
    _write(tmp_path, f"packages/config/{config}", json.dumps(aliases))
    _git(tmp_path, "commit", "-qam", "aliases")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == [f"packages/config/{config}"]
    extended = _MOD.extended_configs(tmp_path)
    assert set(changed) | {"packages/config/package.json"} <= extended.names
    assert "packages/config/unread.json" not in extended.names
    projects = ["apps/web", "apps/admin"]
    assert select_projects_for_delta(projects, changed, extended) == projects


@pytest.mark.parametrize(
    ("exports", "read", "unread"),
    [
        # under `require`, whichever condition comes first
        ({"import": "./esm.json", "require": "./cjs.json"}, "cjs.json", "esm.json"),
        # a condition whose config does not exist gives way to the next
        (
            {"import": "./esm.json", "require": "./gone.json", "default": "./d.json"},
            "d.json",
            "esm.json",
        ),
        # a JavaScript entry names the config beside it
        ({"browser": "./browser.json", "default": "./index.js"}, "index.json", "browser.json"),
        # the first that exists is read, and one after it never is
        ({"require": "./cjs.json", "default": "./d.json"}, "cjs.json", "d.json"),
    ],
    ids=["require", "missing-target", "beside-a-js-target", "first-that-exists"],
)
def test_a_workspace_package_an_extends_names_counts_the_config_typescript_resolves(
    tmp_path: Path, exports: dict[str, str], read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) resolves a package `extends` as a CommonJS
    lookup with types, trying the conditions of `exports` in their order and moving to
    the next when a target does not exist: a window that edits only the path aliases of
    the config it reads rebuilds every member, and one that edits a config it never
    reads, under `import` or `browser` or after the one it reads, rebuilds none."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": "@org/config"}))
    manifest = {"name": "@org/config", "exports": {".": exports}}
    _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    aliases = {"compilerOptions": {"paths": {"@app/*": ["src/*"]}}}
    for name in (read, unread):
        _write(tmp_path, f"packages/config/{name}", json.dumps(aliases))
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((read, projects), (unread, [])):
        changed = [f"packages/config/{name}"]
        assert select_projects_for_delta(projects, changed, extended) == rebuilt, name


@pytest.mark.parametrize(
    ("conditions", "picked", "counted"),
    [
        ({"types@<4.0": "./old.json", "default": "./new.json"}, None, {"old.json", "new.json"}),
        ({"default": "./new.json", "types@<4.0": "./old.json"}, "new.json", {"new.json"}),
        (
            {"types@>=6.0": "./new.json", "types@>=5.0": "./old.json", "default": "./new.json"},
            None,
            {"old.json", "new.json"},
        ),
    ],
    ids=["ranged-first", "ranged-after", "ranged-reuses-the-fallback"],
)
def test_a_config_an_exports_key_for_a_typescript_range_names_counts_but_is_never_picked(
    tmp_path: Path, conditions: dict[str, str], picked: str | None, counted: set[str]
) -> None:
    """TypeScript reads a `types@<range>` target only when its own version is in the
    range, which the harness does not test: while such a target could come first, the
    config a project extends is unknown and both count; after the one read, it does
    not."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": "@org/config"}))
    manifest = {"name": "@org/config", "exports": {".": conditions}}
    _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    for name in ("old.json", "new.json"):
        _write(tmp_path, f"packages/config/{name}", "{}")
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path)
    names = {"old.json", "new.json"}
    assert {name for name in names if f"packages/config/{name}" in extended.names} == counted
    config = tmp_path / "apps/web/tsconfig.json"
    got = _extended_config(config, "@org/config")
    assert got == (None if picked is None else tmp_path / "node_modules/@org/config" / picked)


def test_a_missing_target_of_a_range_between_two_of_the_fallback_counts(
    tmp_path: Path,
) -> None:
    """`types@>=6.0` and `default` name `new.json`, and `types@>=5.0` between them names
    `old.json`, which no commit holds yet: every TypeScript reads `new.json`, and a window
    that adds `old.json` moves 5.x to it, so the name counts."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": "@org/config"}))
    conditions = {"types@>=6.0": "./new.json", "types@>=5.0": "./old.json", "default": "./new.json"}
    manifest = {"name": "@org/config", "exports": {".": conditions}}
    _write(tmp_path, "packages/config/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/config/new.json", "{}")
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, "@org/config") == (
        tmp_path / "node_modules/@org/config/new.json"
    )
    projects = ["apps/web", "apps/admin"]
    extended = _MOD.extended_configs(tmp_path)
    assert select_projects_for_delta(projects, ["packages/config/old.json"], extended) == projects


def test_a_checkout_reached_through_a_link_counts_the_extends_chain_of_a_linked_package(
    tmp_path: Path,
) -> None:
    """The checkout's path passes a link (`link` to `real`), and a workspace package linked
    under node_modules extends `./base.json`: TypeScript reads the package's config at its
    real path, under the checkout's real path, and follows its `extends` from there. A
    window that edits only `base.json` rebuilds every member."""
    real = tmp_path / "real"
    _write(real, ".gitignore", "node_modules/\n")
    _write(real, "apps/web/tsconfig.json", json.dumps({"extends": "@org/config/strict.json"}))
    _write(real, "packages/config/package.json", json.dumps({"name": "@org/config"}))
    _write(real, "packages/config/strict.json", json.dumps({"extends": "./base.json"}))
    _write(real, "packages/config/base.json", "{}")
    (real / "node_modules/@org").mkdir(parents=True)
    (real / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(real, "init", "-q")
    _git(real, "add", "-A")
    (tmp_path / "link").symlink_to("real")
    extended = _MOD.extended_configs(tmp_path / "link")
    assert "packages/config/base.json" in extended.names
    projects = ["apps/web", "apps/admin"]
    changed = ["packages/config/base.json"]
    assert select_projects_for_delta(projects, changed, extended) == projects


def test_a_link_whose_target_leaves_another_link_counts_that_link(tmp_path: Path) -> None:
    """`aliases.json` links to `current/../aliases.json`, and `current` to `v1/config`:
    the kernel follows `current` before the `..`, so TypeScript reads `v1/aliases.json`.
    A commit that only points `current` at `v2/config` moves the config to
    `v2/aliases.json`, and rebuilds every member."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "./aliases.json"}))
    for version in ("v1", "v2"):
        _write(tmp_path, f"{version}/config/README.md", "")
        _write(tmp_path, f"{version}/aliases.json", "{}")
    (tmp_path / "current").symlink_to("v1/config")
    (tmp_path / "aliases.json").symlink_to("current/../aliases.json")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "current").unlink()
    (tmp_path / "current").symlink_to("v2/config")
    _git(tmp_path, "commit", "-qam", "retarget")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == ["current"]
    extended = _MOD.extended_configs(tmp_path)
    assert {"aliases.json", "current", "v2/aliases.json"} <= extended.names
    projects = ["packages/a", "packages/b"]
    assert select_projects_for_delta(projects, changed, extended) == projects


@pytest.mark.parametrize(
    ("exports", "spec", "nearer", "read"),
    [
        # a key that names the subpath wins even when it maps it to null
        (
            {"./base": None, "./*": "./wild/*.json"},
            "@org/config/base",
            "wild/base.json",
            "base.json",
        ),
        # targets TypeScript rejects
        (
            {"./base.json": "./x/../aliases.json"},
            "@org/config/base.json",
            "aliases.json",
            "base.json",
        ),
        ({"./base.json": "././aliases.json"}, "@org/config/base.json", "aliases.json", "base.json"),
        (
            {"./base.json": "./node_modules/x/aliases.json"},
            "@org/config/base.json",
            "node_modules/x/aliases.json",
            "base.json",
        ),
        ({"./*": "./*"}, "@org/config/x/../base.json", "base.json", "base.json"),
        ({"./": "./"}, "@org/config/x/../base.json", "base.json", "base.json"),
        ({"./c/": "./cfgs"}, "@org/config/c/base.json", "cfgsbase.json", "c/base.json"),
    ],
    ids=["exact-null", "dot-dot-target", "dot-target", "node-modules-target"]
    + ["dot-dot-star", "dot-dot-folder", "folder-target-without-a-slash"],
)
def test_a_nearer_package_whose_exports_name_no_config_gives_way_to_an_ancestor_s(
    tmp_path: Path, exports: dict[str, Any], spec: str, nearer: str, read: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads the same package in an ancestor
    `node_modules` when the nearer one's `exports` maps the entry to nothing: by a key that
    names the subpath with null, which leaves the patterns untried, or to a target it
    rejects, with a `.`, `..` or `node_modules` segment after its `./` or in the part of
    the subpath a star or folder key fills in, or a folder key's target that does not end
    in `/`. A window that edits only the ancestor's config rebuilds every member, and one
    that edits the nearer file the target would name rebuilds none."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": spec}))
    near = {"name": "@org/config", "exports": exports}
    _write(tmp_path, "packages/near/package.json", json.dumps(near))
    _write(tmp_path, f"packages/near/{nearer}", "{}")
    _write(tmp_path, "packages/config/package.json", json.dumps({"name": "@org/config"}))
    _write(tmp_path, f"packages/config/{read}", "{}")
    (tmp_path / "apps/web/node_modules/@org").mkdir(parents=True)
    (tmp_path / "apps/web/node_modules/@org/config").symlink_to("../../../../packages/near")
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    got = _extended_config(tmp_path / "apps/web/tsconfig.json", spec)
    assert got == tmp_path / "node_modules/@org/config" / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((f"packages/config/{read}", projects), (f"packages/near/{nearer}", [])):
        assert select_projects_for_delta(projects, [name], extended) == rebuilt, name


@pytest.mark.parametrize(
    ("exports", "spec", "beside"),
    [
        ({"./base": "./base"}, "@org/cfg/base", ["base.json", "base/tsconfig.json"]),
        ({"./base": "./base"}, "@org/cfg/base", ["base"]),
        ({"./*": "./*"}, "@org/cfg/base", ["base.json", "base/tsconfig.json"]),
        ({"./cfg/": "./cfg/"}, "@org/cfg/cfg/base", ["cfg/base.json", "cfg/base/tsconfig.json"]),
        ({"./base": "./base.cfg"}, "@org/cfg/base", ["base.cfg", "base.json", "base.cfg.json"]),
        ({"./base": "./base.mjs"}, "@org/cfg/base", ["base.mjs", "base.json", "base.mjs.json"]),
        ({"./base": "./base.tsx"}, "@org/cfg/base", ["base.tsx", "base.json", "base.tsx.json"]),
        ({"./base": "./base.d.mts"}, "@org/cfg/base", ["base.d.mts", "base.json", "base.d.json"]),
    ],
    ids=["no-ending", "no-ending-file", "pattern-no-ending", "folder-no-ending"]
    + ["unknown-ending", "mjs", "tsx", "d-mts"],
)
def test_an_exports_target_names_a_config_only_by_a_json_js_ts_or_d_ts_ending(
    tmp_path: Path, exports: dict[str, str], spec: str, beside: list[str]
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads an `exports` target as a config only
    when it ends in `.json`, or in `.js`, `.ts` or `.d.ts` with the `.json` file beside
    it (`loadFileNameFromPackageJsonField` with JSON alone): it reads no target without
    an ending, exact, pattern or folder, as it is, with `.json` added or as a directory,
    and none that ends in `.cfg`, `.mjs`, `.tsx` or `.d.mts`. It reports the config as not
    found, and a window that edits only a file beside such a target rebuilds no member."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": spec, "files": ["index.ts"]}))
    manifest = {"name": "@org/cfg", "exports": exports}
    _write(tmp_path, "node_modules/@org/cfg/package.json", json.dumps(manifest))
    for name in beside:
        _write(tmp_path, f"node_modules/@org/cfg/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _extended_config(tmp_path / "tsconfig.json", spec) is None
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for name in beside:
        changed = [f"node_modules/@org/cfg/{name}"]
        assert select_projects_for_delta(projects, changed, extended) == [], name


def _versioned_package(tmp_path: Path, spec: str, manifest: dict[str, Any]) -> None:
    """A checkout whose `apps/web` extends `spec`, a workspace package linked under
    node_modules with `manifest` as its `package.json`."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": spec}))
    _write(
        tmp_path, "packages/config/package.json", json.dumps({"name": "@org/config", **manifest})
    )
    (tmp_path / "node_modules/@org").mkdir(parents=True)
    (tmp_path / "node_modules/@org/config").symlink_to("../../packages/config")


@pytest.mark.parametrize(
    ("spec", "manifest", "read", "unread"),
    [
        (
            "@org/config/base.json",
            {"typesVersions": {"*": {"base.json": ["alt/aliases.json"]}}},
            "alt/aliases.json",
            "base.json",
        ),
        (
            "@org/config/base.json",
            {"typesVersions": {"*": {"*.json": ["a/*.json"], "b*": ["b/*"]}}},
            "b/ase.json",
            "a/base.json",
        ),
        ("@org/config/base.json", {"typesVersions": {"*": {"base.json": ["x"]}}}, "x.json", "x"),
        (
            "@org/config/base.json",
            {"typesVersions": {"*": {"base.json": ["x.js"]}}},
            "x.json",
            "base.json",
        ),
        (
            "@org/config/base.json",
            {"typesVersions": {"*": {"other/*": ["dist/*"]}}},
            "base.json",
            "dist/base.json",
        ),
        (
            "@org/config",
            {"typesVersions": {"*": {"tsconfig": ["alt.json"]}}},
            "alt.json",
            "tsconfig.json",
        ),
        (
            "@org/config",
            {"tsconfig": "cfg/base.json", "typesVersions": {"*": {"cfg/base.json": ["alt.json"]}}},
            "alt.json",
            "cfg/base.json",
        ),
        (
            "@org/config/configs",
            {"typesVersions": {"*": {"tsconfig": ["x.json"]}}},
            "configs/x.json",
            "configs/tsconfig.json",
        ),
        (
            "@org/config/node",
            {"typesVersions": {"*": {"*": ["configs/*"]}}},
            "configs/node/configs/tsconfig.json",
            "configs/node/tsconfig.json",
        ),
        # the pattern, not the filled-in target, says whether the target is read as it is
        (
            "@org/config/base.js",
            {"typesVersions": {"*": {"*": ["dist/*"]}}},
            "dist/base.json",
            "dist/base.js",
        ),
        # an `exports` of false resolves nothing, as a missing one
        (
            "@org/config/base.json",
            {"exports": False, "typesVersions": {"*": {"base.json": ["alt.json"]}}},
            "alt.json",
            "base.json",
        ),
        # a star that stands for nothing stays in the target as written
        (
            "@org/config/base",
            {"typesVersions": {"*": {"base*": ["alt/x*.json"]}}},
            "alt/x*.json",
            "alt/x.json",
        ),
        # a field naming the package's directory maps "", which no key names
        (
            "@org/config",
            {"tsconfig": ".", "typesVersions": {"*": {".": ["dot.json"]}}},
            "tsconfig.json",
            "dot.json",
        ),
        (
            "@org/config",
            {"tsconfig": ".", "typesVersions": {"*": {"": ["empty.json"]}}},
            "tsconfig.json",
            "empty.json",
        ),
        # a target naming the package's directory reads the package's `tsconfig` field
        (
            "@org/config/sub",
            {"tsconfig": "./own.json", "typesVersions": {"*": {"sub": ["."]}}},
            "own.json",
            "tsconfig.json",
        ),
        (
            "@org/config/sub",
            {
                "tsconfig": "./own.json",
                "typesVersions": {"*": {"sub": ["."], "own.json": ["a.json"]}},
            },
            "a.json",
            "own.json",
        ),
        # one ending in `/` names a directory TypeScript does not take for the package's
        (
            "@org/config/sub",
            {"tsconfig": "./own.json", "typesVersions": {"*": {"sub": ["./"]}}},
            "tsconfig.json",
            "own.json",
        ),
        ("@org/config/sub", {"typesVersions": {"*": {"sub": ["d/"]}}}, "d/.json", "d.json"),
        ("@org/config/sub", {"typesVersions": {"*": {"sub": ["d/"]}}}, "d/tsconfig.json", "d.json"),
        (
            "@org/config",
            {"typesVersions": {"*": {"tsconfig": ["d/"]}}},
            "d/tsconfig.json",
            "d.json",
        ),
        # an ending before the `/` does not make the target a file to try as it is
        (
            "@org/config/sub",
            {"typesVersions": {"*": {"sub": ["cfg.json/", "fallback.json"]}}},
            "fallback.json",
            "cfg.json",
        ),
        (
            "@org/config",
            {"typesVersions": {"*": {"tsconfig": ["cfg.json/", "fallback.json"]}}},
            "fallback.json",
            "cfg.json",
        ),
    ],
    ids=["subpath", "longest-pattern", "added-json", "beside-a-js-target", "no-key"]
    + ["package-tsconfig", "package-field", "directory-tsconfig", "target-directory"]
    + ["pattern-without-an-ending", "false-exports", "empty-star"]
    + ["directory-field", "directory-field-empty-key", "target-package-field"]
    + ["target-package-field-mapped", "target-package-slash", "target-folder-dot-json"]
    + ["target-folder", "directory-map-folder", "target-folder-with-an-ending"]
    + ["directory-map-folder-with-an-ending"],
)
def test_a_package_extends_counts_the_config_its_types_versions_maps_it_to(
    tmp_path: Path, spec: str, manifest: dict[str, Any], read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) maps a package `extends` without `exports`
    through the package's `typesVersions`: the subpath, or in the directory it or a
    target names the file the `tsconfig` field names or `tsconfig`, by the key that names
    it or the pattern with the longest part before its star, and reads the first of its
    targets that exists, never the path itself once a key matches. A window that edits
    only the path aliases of the file it reads rebuilds every member, and one that edits a
    file it does not read rebuilds none."""
    _versioned_package(tmp_path, spec, manifest)
    aliases = {"compilerOptions": {"paths": {"@app/*": ["src/*"]}}}
    for name in (read, unread):
        _write(tmp_path, f"packages/config/{name}", json.dumps(aliases))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    aliases["compilerOptions"]["paths"] = {"@app/*": ["lib/*"]}
    _write(tmp_path, f"packages/config/{read}", json.dumps(aliases))
    _git(tmp_path, "commit", "-qam", "aliases")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == [f"packages/config/{read}"]
    extended = _MOD.extended_configs(tmp_path)
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, spec) == tmp_path / "node_modules/@org/config" / read
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [f"packages/config/{name}"], extended) == (
            rebuilt
        ), name


@pytest.mark.parametrize(
    ("versions", "picked", "counted"),
    [
        (
            {">=6.0": {"base.json": ["six.json"]}, "*": {"base.json": ["star.json"]}},
            None,
            {"six.json", "star.json", "base.json"},
        ),
        # 5.9.3 takes the range's map, which names no `base.json`, and reads the path
        (
            {">=4.0": {"index.d.ts": ["six.json"]}, "*": {"base.json": ["star.json"]}},
            None,
            {"star.json", "base.json"},
        ),
        (
            {"*": {"base.json": ["star.json"]}, ">=6.0": {"base.json": ["six.json"]}},
            "star.json",
            {"star.json"},
        ),
        ({">=6.0": {"base.json": ["six.json"]}}, None, {"six.json", "base.json"}),
        # JavaScript visits a key that names an array index first: 5.9.3 reads five.json
        (
            {"*": {"base.json": ["star.json"]}, "5": {"base.json": ["five.json"]}},
            None,
            {"five.json", "star.json", "base.json"},
        ),
    ],
    ids=["ranged-first", "ranged-first-maps-nothing", "ranged-after", "ranged-alone"]
    + ["index-key-after"],
)
def test_a_config_a_types_versions_range_maps_counts_but_is_never_picked(
    tmp_path: Path, versions: dict[str, Any], picked: str | None, counted: set[str]
) -> None:
    """TypeScript takes the map of the first `typesVersions` range that holds its own
    version, which the harness does not test, and reads the path itself when that map has
    no key for the subpath: while a range comes before `*`, the config a project extends
    is unknown and each target and the path count, and once `*`, the first key, matches,
    the path itself is never read."""
    _versioned_package(tmp_path, "@org/config/base.json", {"typesVersions": versions})
    names = {"six.json", "five.json", "star.json", "base.json"}
    for name in names:
        _write(tmp_path, f"packages/config/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path)
    assert {name for name in names if f"packages/config/{name}" in extended.names} == counted
    config = tmp_path / "apps/web/tsconfig.json"
    got = _extended_config(config, "@org/config/base.json")
    assert got == (None if picked is None else tmp_path / "node_modules/@org/config" / picked)


_SUB = {"typesVersions": {"*": {"sub": ["root.json"]}}}


@pytest.mark.parametrize(
    ("manifest", "read", "unread"),
    [
        (_SUB, "sub/own.json", "root.json"),
        ({"exports": None, **_SUB}, "root.json", "sub/own.json"),
        ({"exports": None}, "sub/tsconfig.json", "sub/own.json"),
    ],
    ids=["no-exports", "null-exports", "null-exports-no-key"],
)
def test_a_subpath_s_own_manifest_is_read_only_where_the_package_has_no_exports_field(
    tmp_path: Path, manifest: dict[str, Any], read: str, unread: str
) -> None:
    """TypeScript reads the `package.json` in the directory a package subpath names, its
    `tsconfig` field included, and not the package's `typesVersions`, only when the
    package's manifest holds no `exports` field at all: one that is null resolves nothing
    but still sends the lookup through the package's own manifest, and then the subpath's
    tsconfig.json."""
    _versioned_package(tmp_path, "@org/config/sub", manifest)
    _write(tmp_path, "packages/config/sub/package.json", json.dumps({"tsconfig": "./own.json"}))
    for name in (read, unread):
        _write(tmp_path, f"packages/config/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path)
    assert f"packages/config/{read}" in extended.names
    assert f"packages/config/{unread}" not in extended.names
    config = tmp_path / "apps/web/tsconfig.json"
    got = _extended_config(config, "@org/config/sub")
    assert got == tmp_path / "node_modules/@org/config" / read


@pytest.mark.parametrize(
    ("spec", "unread"),
    [("@org/config/base.js", "base.js"), ("@org/config/base.d.ts", "base.d.ts")]
    + [("@org/config/base", "base")],
    ids=["js", "declaration", "no-ending"],
)
def test_a_package_entry_reads_the_json_config_typescript_finds_for_it(
    tmp_path: Path, spec: str, unread: str
) -> None:
    """TypeScript 5.9.3 reads the `.json` file beside a package `extends` entry ending in
    `.js`, `.ts` or `.d.ts`, and the entry with `.json` added when it has no ending, never
    the entry's own file: a window that edits only that file rebuilds no member."""
    _versioned_package(tmp_path, spec, {})
    for name in ("base.json", unread):
        _write(tmp_path, f"packages/config/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path)
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, spec) == tmp_path / "node_modules/@org/config/base.json"
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in (("base.json", projects), (unread, [])):
        assert select_projects_for_delta(projects, [f"packages/config/{name}"], extended) == (
            rebuilt
        ), name


@pytest.mark.parametrize(
    ("field", "read", "unread"),
    [
        ("./own.ts", "own.json", "own.ts"),
        ("./own.js", "own.json", "own.js"),
        ("./own.d.ts", "own.json", "own.d.ts"),
        ("./own", "own.json", "own"),
        # with no `.json` file beside it, the field with `.json` added
        ("./own.ts", "own.ts.json", "own.ts"),
        # a field ending in `/` names a directory: only its tsconfig.json
        ("./cfg/", "cfg/tsconfig.json", "cfg.json"),
        ("./own.ts/", "own.ts/tsconfig.json", "own.json"),
    ],
    ids=["ts", "js", "declaration", "no-ending", "added-json", "directory", "ts-directory"],
)
def test_a_package_tsconfig_field_reads_the_json_config_typescript_finds_for_it(
    tmp_path: Path, field: str, read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads the file a package's `tsconfig` field
    names as it reads a package entry: the `.json` file beside one ending in `.js`, `.ts`
    or `.d.ts`, then the field with `.json` added, never the own file of a field that does
    not end in `.json`, and only the tsconfig.json in a field that ends in `/`. A window
    that edits only the file it reads rebuilds every member, and one that edits a file it
    does not read rebuilds none."""
    _versioned_package(tmp_path, "@org/config", {"tsconfig": field})
    for name in (read, unread, "tsconfig.json"):
        _write(tmp_path, f"packages/config/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _write(tmp_path, f"packages/config/{read}", json.dumps({"compilerOptions": {"paths": {}}}))
    _git(tmp_path, "commit", "-qam", "aliases")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == [f"packages/config/{read}"]
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, "@org/config") == tmp_path / "node_modules/@org/config" / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [f"packages/config/{name}"], extended) == (
            rebuilt
        ), name
    listed = tmp_path / "changed.txt"
    listed.write_bytes(os.fsencode(changed[0]) + b"\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr


# More `..` than a checkout's path has directories: it normalizes to the root.
_PAST_THE_ROOT = "/".join([".."] * 64)


def _assert_no_config_at_the_root() -> None:
    """The lookups that reach the root stat the host's own `/`: a config there would be
    the one they find."""
    held = [p for p in ("/.json", "/tsconfig.json") if os.path.lexists(p)]
    assert not held, f"these tests need a host whose root holds no {held}"


@pytest.mark.parametrize(
    ("spec", "manifest", "tried", "read"),
    [
        (
            "@org/config/sub",
            {"typesVersions": {"*": {"sub": [_PAST_THE_ROOT, "fallback.json"]}}},
            ["/.json", "/tsconfig.json"],
            "fallback.json",
        ),
        ("@org/config", {"tsconfig": _PAST_THE_ROOT}, ["/tsconfig.json"], "tsconfig.json"),
        (
            "@org/config",
            {"typesVersions": {"*": {"tsconfig": [_PAST_THE_ROOT]}}},
            ["/tsconfig.json"],
            None,
        ),
    ],
    ids=["subpath-map-target", "tsconfig-field", "directory-map-target"],
)
def test_a_package_lookup_that_reaches_the_root_tries_what_typescript_tries_there(
    tmp_path: Path, spec: str, manifest: dict[str, Any], tried: list[str], read: str | None
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`, its stat calls traced) tries `/.json` and
    `/tsconfig.json` for a subpath's `typesVersions` target that normalizes to the root,
    and then the next target, but only `/tsconfig.json` for such a `tsconfig` field or
    directory's `typesVersions` target, whose name ends in the separator: then the
    package's tsconfig.json for the field, and nothing after a matched key's last target.
    The check answers and does not fail."""
    _assert_no_config_at_the_root()
    _versioned_package(tmp_path, spec, manifest)
    _write(tmp_path, "packages/config/fallback.json", "{}")
    _write(tmp_path, "packages/config/tsconfig.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "apps/web/tsconfig.json"
    root = Path("/")
    candidates, _ = _MOD._extends_candidates(config, spec)
    assert [path for path in candidates if path.parent == root] == [Path(p) for p in tried]
    got = _extended_config(config, spec)
    assert got == (None if read is None else tmp_path / "node_modules/@org/config" / read)
    listed = tmp_path / "changed.txt"
    listed.write_bytes(f"packages/config/{read}\0".encode() if read else b"src/a.ts\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == (0 if read else 1), out.stderr


def test_a_relative_extends_that_reaches_the_root_names_no_config(tmp_path: Path) -> None:
    """TypeScript 5.9.3 tries `/` and then `/.json` for an `extends` that normalizes to the
    root, and reports the config as not found: no name in the checkout counts, and a
    window that edits a source file is no config change."""
    _assert_no_config_at_the_root()
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": _PAST_THE_ROOT}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "tsconfig.json"
    assert _MOD._extends_candidates(config, _PAST_THE_ROOT) == ([Path("/"), Path("/.json")], 2)
    assert _extended_config(config, _PAST_THE_ROOT) is None
    assert _MOD.extended_configs(tmp_path).names == set()
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"src/a.ts\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == 1, out.stderr


@pytest.mark.parametrize(
    ("config", "spec", "read", "unread"),
    [
        # a leading dot alone does not make a path: `.cfg` names a package
        (
            "apps/web/tsconfig.json",
            ".cfg/base.json",
            "apps/web/node_modules/.cfg/base.json",
            "apps/web/.cfg/base.json",
        ),
        # `.` and `..` name a directory, read as a package's, never a file beside it
        ("apps/web/tsconfig.app.json", ".", "apps/web/base.json", "apps/web.json"),
        ("apps/web/tsconfig.json", "..", "apps/tsconfig.json", "apps.json"),
        # a backslash is a `/`
        ("apps/web/tsconfig.json", ".\\base.json", "apps/web/base.json", "apps/web/.\\base.json"),
    ],
    ids=["dot-name", "dot", "dot-dot", "backslash"],
)
def test_an_extends_entry_is_a_path_only_when_it_starts_with_dot_slash_or_dot_dot_slash(
    tmp_path: Path, config: str, spec: str, read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads an `extends` entry, its backslashes as
    `/`, as a path only when it is rooted or starts with `./` or `../`. It resolves
    `.cfg/base.json` under node_modules, and `.` or `..` as a directory: the `tsconfig`
    field of its `package.json`, then its tsconfig.json. A window that edits only the
    config it reads rebuilds every member, and one that edits the file the entry as
    written would name rebuilds none."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, config, json.dumps({"extends": spec}))
    _write(tmp_path, "apps/web/package.json", json.dumps({"tsconfig": "./base.json"}))
    for name in (read, unread):
        _write(tmp_path, name, "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _extended_config(tmp_path / config, spec) == tmp_path / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["packages/a", "packages/b"]
    for name, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [name], extended) == rebuilt, name


def test_a_package_subpath_with_dot_dot_is_resolved_by_name_not_through_the_link(
    tmp_path: Path,
) -> None:
    """TypeScript 5.9.3 resolves `@org/config/../other/base.json` by name, to
    node_modules/@org/other/base.json, which is missing, and does not follow the
    `@org/config` link to the `packages/other/base.json` beside its target: that file
    does not count."""
    _versioned_package(tmp_path, "@org/config/../other/base.json", {})
    _write(tmp_path, "packages/other/base.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, "@org/config/../other/base.json") is None
    assert "packages/other/base.json" not in _MOD.extended_configs(tmp_path).names


@pytest.mark.parametrize(
    ("name", "exports", "read", "unread"),
    [
        (
            "@org/config",
            {"./base.json": "./base.json"},
            "packages/config",
            "node_modules/@org/config",
        ),
        (
            "@org/config",
            {"./other.json": "./b.json"},
            "node_modules/@org/config",
            "packages/config",
        ),
        # TypeScript compares the name's segments, a last empty one dropped
        (
            "@org/config/",
            {"./base.json": "./base.json"},
            "packages/config",
            "node_modules/@org/config",
        ),
    ],
    ids=["own-exports", "own-exports-map-nothing", "name-ending-in-a-slash"],
)
def test_an_extends_entry_with_its_own_package_s_name_reads_that_package_s_exports_first(
    tmp_path: Path, name: str, exports: dict[str, str], read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) resolves an `extends` entry that starts with
    the name of the package its config lies in through that package's own `exports`,
    which needs no link under node_modules (a pnpm workspace has none), and looks under
    node_modules only when they map it to nothing. A window that edits only the config it
    reads rebuilds every member, and one that edits the other rebuilds none."""
    read, unread = f"{read}/base.json", f"{unread}/base.json"
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(
        tmp_path, "packages/config/tsconfig.json", json.dumps({"extends": "@org/config/base.json"})
    )
    own = {"name": name, "exports": exports}
    _write(tmp_path, "packages/config/package.json", json.dumps(own))
    _write(tmp_path, "packages/config/base.json", "{}")
    _write(tmp_path, "node_modules/@org/config/package.json", json.dumps({"name": "@org/config"}))
    _write(tmp_path, "node_modules/@org/config/base.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "packages/config/tsconfig.json"
    assert _extended_config(config, "@org/config/base.json") == tmp_path / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for changed, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [changed], extended) == rebuilt, changed


@pytest.mark.parametrize(
    ("where", "fallback", "read", "unread"),
    [
        ("app", "./two.js", "two.json", "one.json"),
        ("app", "./two.d.ts", "two.json", "one.json"),
        ("app", {"default": "./two.ts"}, "two.json", "one.json"),
        # no `.json` file stands beside a `.mjs` one
        ("app", "./two.mjs", "one.json", "two.json"),
        # a lookup under node_modules makes one pass
        ("node_modules/app", "./two.js", "one.json", "two.json"),
    ],
    ids=["js", "d-ts", "condition", "mjs", "node-modules"],
)
def test_an_entry_its_own_package_exports_reads_the_json_beside_a_js_ts_or_d_ts_target_first(
    tmp_path: Path, where: str, fallback: object, read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) resolves an entry through its own package's
    `exports` in two passes: the first tries only the `.json` file beside each `.js`, `.ts`
    or `.d.ts` target, the second every target in order. With `["./one.json", "./two.js"]`
    and both files present it reads `two.json` and never looks for `one.json`, where a
    lookup under node_modules reads `one.json`. A window that edits only the config it
    reads rebuilds every member, and one that edits only the other rebuilds none."""
    read, unread = f"{where}/{read}", f"{where}/{unread}"
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "package.json", json.dumps({"name": "root"}))
    manifest = {"name": "app", "exports": {"./cfg": ["./one.json", fallback]}}
    _write(tmp_path, f"{where}/package.json", json.dumps(manifest))
    for name in (read, unread):
        _write(tmp_path, name, json.dumps({"compilerOptions": {"paths": {}}}))
    project = "app/tsconfig.json" if where == "app" else "tsconfig.json"
    _write(tmp_path, project, json.dumps({"extends": "app/cfg"}))
    # an edit, as the window's diff reads it: `app`'s own files can import `app/cfg` by
    # the package's name, and a config check without a base reads each path as added
    base = _commit(tmp_path, "base")
    assert _extended_config(tmp_path / project, "app/cfg") == tmp_path / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for changed, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [changed], extended) == rebuilt, changed
        out = _run("has-config", tmp_path, changed, "--base", base)
        assert out.returncode == (0 if rebuilt else 1), (changed, out.stderr)


def test_the_manifests_an_extends_entry_reads_are_the_ones_typescript_reads(
    tmp_path: Path,
) -> None:
    """The `package.json` files that count for an entry follow it as TypeScript 5.9.3
    (`strace` of `tsc --showConfig`) looks for them, whether the checkout holds them or
    not: the directory's for `.` and `..`, the package's the config lies in for any other
    entry, its name or not, a backslash read as `/`, and none under node_modules for an
    entry with a `:`."""
    _write(tmp_path, "packages/config/package.json", json.dumps({"name": "@org/config"}))
    for package in ("@org/config", "cfg:base"):
        _write(tmp_path, f"packages/config/node_modules/{package}/package.json", "{}")
    config = tmp_path / "packages/config/tsconfig.json"
    own = tmp_path / "packages/config/package.json"
    linked = tmp_path / "packages/config/node_modules/@org/config/package.json"
    assert _MOD._manifests_read(config, ".") == [own]
    assert _MOD._manifests_read(config, "..") == [tmp_path / "packages/package.json"]
    read = _MOD._manifests_read(config, "@org\\config\\base.json")
    assert [manifest for manifest in read if manifest.is_file()] == [own, linked]
    assert read[:2] == [own, linked]
    assert tmp_path / "packages/node_modules/@org/config/package.json" in read
    assert _MOD._manifests_read(config, "cfg:base") == [own]
    assert _MOD._manifests_read(config, ".\\base.json") == []


def test_a_config_found_through_a_link_extends_from_where_the_link_points(
    tmp_path: Path,
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads a config it finds by package name at its
    real path, and resolves that config's own `extends` from there: a linked config
    package's `../shared/base.json` is the checkout's `packages/shared/base.json`, and a
    window that edits only it rebuilds every member."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps({"extends": "@org/tsconfig/app.json"}))
    _write(tmp_path, "packages/tsconfig/package.json", json.dumps({"name": "@org/tsconfig"}))
    _write(tmp_path, "packages/tsconfig/app.json", json.dumps({"extends": "../shared/base.json"}))
    _write(tmp_path, "packages/shared/base.json", "{}")
    (tmp_path / "apps/web/node_modules/@org").mkdir(parents=True)
    (tmp_path / "apps/web/node_modules/@org/tsconfig").symlink_to("../../../../packages/tsconfig")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path)
    assert "packages/shared/base.json" in extended.names
    projects = ["apps/web", "apps/admin"]
    assert select_projects_for_delta(projects, ["packages/shared/base.json"], extended) == projects


@pytest.mark.parametrize(
    ("where", "entry"),
    [("checkout", "@org/cfg/base"), ("node_modules", "@org/cfg/base"), ("checkout", "#base")],
    ids=["exports", "exports-in-node-modules", "imports"],
)
def test_a_config_its_own_package_maps_an_entry_to_extends_from_where_it_is_found(
    tmp_path: Path, where: str, entry: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads a config that the `exports` or `imports`
    of the package its config lies in map an entry to where it finds it, and resolves that
    config's own `extends` and `include` from there, not from where its link points: only
    a config it finds under node_modules is read at its real path. That holds for a
    package inside node_modules too, whose own export is also the path a lookup under
    node_modules reaches. A window that edits only the aliases config TypeScript reads
    rebuilds every member, and one that edits the one beside the link's target rebuilds
    none."""
    package = "app" if where == "checkout" else "node_modules/@org/cfg"
    exports = {"./app.json": "./app.json", "./base": "./base.json"}
    manifest = {"name": "@org/cfg", "exports": exports, "imports": {"#base": "./base.json"}}
    _write(tmp_path, f"{package}/package.json", json.dumps(manifest))
    _write(tmp_path, f"{package}/app.json", json.dumps({"extends": entry}))
    project = f"{package}/app.json" if where == "checkout" else "tsconfig.json"
    if where == "node_modules":
        _write(tmp_path, project, json.dumps({"extends": "@org/cfg/app.json"}))
    link = tmp_path / package / "base.json"
    link.symlink_to(os.path.relpath(tmp_path / "shared/base.json", link.parent))
    base = {"extends": "./aliases.json", "include": ["src"]}
    _write(tmp_path, "shared/base.json", json.dumps(base))
    read, unread = f"{package}/aliases.json", "shared/aliases.json"
    for name in (read, unread):
        _write(tmp_path, name, json.dumps({"compilerOptions": {"paths": {}}}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    extended = _MOD.extended_configs(tmp_path, [project])
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((read, projects), (unread, [])):
        assert select_projects_for_delta(projects, [name], extended) == rebuilt, name


def _run(
    cmd: str, checkout: Path, changed: str, *args: str, listed_as: str = "--changed-file-list"
) -> subprocess.CompletedProcess[bytes]:
    """The script's `cmd` over a window that changes `changed` alone, in the list
    `listed_as` names."""
    listed = checkout / "changed.txt"
    listed.write_bytes(os.fsencode(changed) + b"\0")
    return subprocess.run(
        [sys.executable, str(_SCRIPT), cmd, "--checkout", str(checkout)]
        + [listed_as, str(listed), *args],
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("imports", "spec", "read", "unread"),
    [
        (
            {"#preset": "./aliases.json"},
            "#preset",
            "aliases.json",
            "node_modules/#preset/tsconfig.json",
        ),
        (
            {"#cfg/*": "./configs/*.json", "#cfg/a*": "./a/*.json"},
            "#cfg/aliases",
            "a/liases.json",
            "configs/aliases.json",
        ),
        (
            {"#preset": {"import": "./esm.json", "default": "./aliases.json"}},
            "#preset",
            "aliases.json",
            "esm.json",
        ),
        # a key that maps the entry to null, and `#/`, leave it to node_modules
        (
            {"#preset": None, "#*": "./wild.json"},
            "#preset",
            "node_modules/#preset/tsconfig.json",
            "wild.json",
        ),
        ({"#/*": "./wild.json"}, "#/base.json", "node_modules/#/base.json", "wild.json"),
        # `imports` has no `.` sugar: a string maps no entry
        ("./aliases.json", "#preset", "node_modules/#preset/tsconfig.json", "aliases.json"),
    ],
    ids=["exact", "longest-pattern", "conditions", "null", "hash-slash", "string"],
)
def test_an_extends_entry_that_starts_with_a_hash_reads_its_package_s_imports_first(
    tmp_path: Path, imports: object, spec: str, read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) resolves an `extends` entry that starts with
    `#` through the `imports` of the package its config lies in, by the keys and targets
    it reads `exports` by, before node_modules, and goes on to node_modules when they map
    it to nothing: by null, as a string, or for an entry that starts with `#/`. A window
    that edits only the config it reads, or the package's `package.json`, rebuilds every
    member, and one that edits the other rebuilds none."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"extends": spec}))
    manifest = {"name": "app", "imports": imports}
    _write(tmp_path, "packages/app/package.json", json.dumps(manifest))
    for name in (read, unread):
        _write(tmp_path, f"packages/app/{name}", json.dumps({"compilerOptions": {"paths": {}}}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "packages/app/tsconfig.json"
    assert _extended_config(config, spec) == tmp_path / "packages/app" / read
    extended = _MOD.extended_configs(tmp_path)
    projects = ["apps/web", "apps/admin"]
    for name, rebuilt in ((read, projects), (unread, []), ("package.json", projects)):
        changed = [f"packages/app/{name}"]
        assert select_projects_for_delta(projects, changed, extended) == rebuilt, name
    out = _run("has-config", tmp_path, f"packages/app/{read}")
    assert out.returncode == 0, out.stderr


def test_an_extends_entry_that_starts_with_a_hash_reads_the_nearest_package_json_alone(
    tmp_path: Path,
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads the `imports` of the nearest
    `package.json` to the config alone: one without `imports` maps the entry to nothing,
    and an outer package's are never read. The nearest one counts as a manifest the entry
    reads."""
    _write(tmp_path, "package.json", json.dumps({"imports": {"#preset": "./aliases.json"}}))
    _write(tmp_path, "aliases.json", "{}")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "app"}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"extends": "#preset"}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "packages/app/tsconfig.json"
    assert _extended_config(config, "#preset") is None
    manifests = _MOD._manifests_read(config, "#preset")
    assert manifests[0] == tmp_path / "packages/app/package.json"
    assert tmp_path / "package.json" not in manifests
    assert "aliases.json" not in _MOD.extended_configs(tmp_path).names


_SELF_NAMED = {"name": "@svc/cfg", "exports": {"./base.json": "./inner.json"}}


@pytest.mark.parametrize(
    ("spec", "manifests", "change", "read"),
    [
        (
            "#cfg",
            {
                "package.json": {"imports": {"#cfg": "./outer.json"}},
                "services/package.json": {"imports": {"#cfg": "./inner.json"}},
            },
            ("services/package.json", None),
            "outer.json",
        ),
        (
            "@svc/cfg/base.json",
            {
                "package.json": {**_SELF_NAMED, "exports": {"./base.json": "./outer.json"}},
                "services/package.json": _SELF_NAMED,
            },
            ("services/package.json", None),
            "outer.json",
        ),
        (
            "@svc/cfg/base.json",
            {"services/package.json": _SELF_NAMED},
            ("services/web/package.json", {"name": "web"}),
            "node_modules/@svc/cfg/base.json",
        ),
        (
            "@svc/cfg/base.json",
            {"services/package.json": _SELF_NAMED},
            ("services/package.json", {**_SELF_NAMED, "name": "@svc/other"}),
            "node_modules/@svc/cfg/base.json",
        ),
        (
            "..",
            {"services/package.json": {"tsconfig": "./inner.json"}, "services/tsconfig.json": {}},
            ("services/package.json", None),
            "services/tsconfig.json",
        ),
    ],
    ids=["imports-deleted", "exports-deleted", "exports-created", "exports-renamed", "dot-dot"],
)
def test_a_package_json_an_extends_entry_looks_for_counts_created_edited_or_deleted(
    tmp_path: Path, spec: str, manifests: dict[str, Any], change: tuple[str, Any], read: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) looks for a `package.json` in each directory
    from the config's up, for any entry that is no path, and reads the first it finds: the
    package's `imports`, then its `name` and `exports`. Deleting a nearer one moves the
    lookup to an outer package, creating one moves it to the new one, and renaming the
    package ends its own `exports` lookup; `..` reads the directory's. A window that does
    any of them rebuilds every member, a deleted file listed as deleted."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "services/web/tsconfig.json", json.dumps({"extends": spec}))
    for name in ("outer.json", "services/inner.json", "node_modules/@svc/cfg/base.json"):
        _write(tmp_path, name, json.dumps({"compilerOptions": {"paths": {}}}))
    _write(tmp_path, "node_modules/@svc/cfg/package.json", json.dumps({"name": "@svc/cfg"}))
    for name, manifest in manifests.items():
        _write(tmp_path, name, json.dumps(manifest))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    path, content = change
    if content is None:
        (tmp_path / path).unlink()
    else:
        _write(tmp_path, path, json.dumps(content))
    config = tmp_path / "services/web/tsconfig.json"
    assert _extended_config(config, spec) == tmp_path / read
    projects = ["apps/web", "apps/admin"]
    listed_as = "--deleted-file-list" if content is None else "--changed-file-list"
    out = _run("filter", tmp_path, path, "--", *projects, listed_as=listed_as)
    assert out.stdout == b"".join(os.fsencode(p) + b"\0" for p in projects), out.stderr


@pytest.mark.parametrize(
    ("imports", "spec", "followed"),
    [
        ({"#preset": "cfg-pkg/base.json"}, "#preset", False),
        ({"#preset": "#other", "#other": "./aliases.json"}, "#preset", False),
        # under a condition for a range of TypeScript versions, which the harness does not test
        (
            {"#preset": {"types@>=99": "cfg-pkg/base.json", "default": "./aliases.json"}},
            "#preset",
            False,
        ),
        # whatever the star stands for
        ({"#c/*": "cfg-pkg/*"}, "#c/x/../base.json", False),
        # a target that starts with `../` or `/` resolves nothing
        ({"#preset": "../aliases.json"}, "#preset", True),
        ({"#preset": "/aliases.json"}, "#preset", True),
    ],
    ids=["bare", "hash", "ranged-condition", "pattern", "dot-dot", "rooted"],
)
def test_a_bare_imports_target_makes_any_change_but_a_source_a_config_change(
    tmp_path: Path, imports: dict[str, Any], spec: str, followed: bool
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) resolves a bare `imports` target, one that
    starts with none of `./`, `../` and `/`, as a module from the package's directory, which
    the walk does not follow: the config a project extends could then be any file, so a
    window that changes any path but a TypeScript source changes a config, and the filter
    keeps every member. A target that starts with `../` or `/` resolves nothing."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "package.json", json.dumps({"name": "app", "imports": imports}))
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": spec, "files": ["index.ts"]}))
    _write(tmp_path, "aliases.json", "{}")
    _write(tmp_path, "node_modules/cfg-pkg/base.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _MOD.extended_configs(tmp_path).followed is followed
    projects = ["apps/web", "apps/admin"]
    for changed, config_change in (("docs/guide.md", not followed), ("apps/web/src/a.ts", False)):
        out = _run("has-config", tmp_path, changed)
        assert out.returncode == (0 if config_change else 1), (changed, out.stderr)
        out = _run("filter", tmp_path, changed, "--", *projects)
        selected = projects if config_change else [p for p in projects if changed.startswith(p)]
        assert out.stdout == b"".join(os.fsencode(p) + b"\0" for p in selected), changed


@pytest.mark.parametrize(
    ("spec", "manifest", "read"),
    [
        (
            "@org/config/base.json",
            {"exports": {"./base.json": "./sub\\base.json"}},
            "sub/base.json",
        ),
        ("@org/config", {"tsconfig": ".\\sub\\base.json"}, "sub/base.json"),
        (
            "@org/config/base.json",
            {"typesVersions": {"*": {"base.json": [".\\sub\\base.json"]}}},
            "sub/base.json",
        ),
        # a `..` the backslashes hide is still one TypeScript rejects
        ("@org/config/base.json", {"exports": {"./base.json": "./x\\..\\base.json"}}, None),
    ],
    ids=["exports-target", "tsconfig-field", "types-versions-target", "exports-dot-dot"],
)
def test_a_backslash_in_a_package_s_config_field_is_a_slash(
    tmp_path: Path, spec: str, manifest: dict[str, Any], read: str | None
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) joins an `exports` target, a `tsconfig` field
    and a `typesVersions` target to the package's path with its backslashes read as `/`."""
    _versioned_package(tmp_path, spec, manifest)
    for name in ("sub/base.json", "base.json", "tsconfig.json"):
        _write(tmp_path, f"packages/config/{name}", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    got = _extended_config(tmp_path / "apps/web/tsconfig.json", spec)
    assert got == (None if read is None else tmp_path / "node_modules/@org/config" / read)


@pytest.mark.parametrize(
    ("spec", "read", "unread"),
    [
        ("@org/config/", "node_modules/@org/config/.json", "node_modules/@org/config.json"),
        (
            "@org/config/sub/",
            "node_modules/@org/config/sub/.json",
            "node_modules/@org/config/sub.json",
        ),
    ],
    ids=["package", "subpath"],
)
def test_a_package_entry_that_ends_in_a_slash_tries_the_file_dot_json_in_it(
    tmp_path: Path, spec: str, read: str, unread: str
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) keeps the `/` that ends a package entry, so
    the file it tries first is `.json` in the directory, not the name with `.json`
    added."""
    _versioned_package(tmp_path, spec, {})
    for name in (read, unread):
        _write(tmp_path, name, "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _extended_config(tmp_path / "apps/web/tsconfig.json", spec) == tmp_path / read


def test_an_extends_entry_with_a_nul_fails_only_its_own_project(tmp_path: Path) -> None:
    """No file has a NUL in its name, and TypeScript 5.9.3 fails the one project whose
    config extends such an entry: the check of a window that edits a source file answers
    for the rest of the checkout."""
    _write(tmp_path, "fixtures/tsconfig.fixture.json", json.dumps({"extends": "./a\0b.json"}))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _MOD.extended_configs(tmp_path).names == {"fixtures/a\0b.json"}
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"src/a.ts\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == 1, out.stderr


def test_an_extends_entry_with_a_colon_names_no_package(tmp_path: Path) -> None:
    """TypeScript 5.9.3 takes `cfg:base` for a URL and reports the config as not found:
    the `node_modules/cfg:base.json` the name would reach does not count."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "cfg:base"}))
    _write(tmp_path, "node_modules/cfg:base.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _MOD._extends_candidates(tmp_path / "tsconfig.json", "cfg:base") == ([], 0)
    assert "node_modules/cfg:base.json" not in _MOD.extended_configs(tmp_path).names


def test_a_commit_that_deletes_a_directory_link_an_extends_passes_changes_a_config(
    tmp_path: Path,
) -> None:
    """Git reports the deleted link by its own name, which the target no longer holds: the
    first name on the extends path the target lacks counts as a config."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "./shared/real.json"}))
    _write(tmp_path, "config/real.json", "{}")
    (tmp_path / "shared").symlink_to("config")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "shared").unlink()
    _git(tmp_path, "commit", "-qam", "drop the link")
    changed = [p for p in _git(tmp_path, "diff", "--name-only", "HEAD~1", "HEAD").split("\n") if p]
    assert changed == ["shared"]
    projects = ["packages/a", "packages/b"]
    extended = _MOD.extended_configs(tmp_path)
    assert select_projects_for_delta(projects, changed, extended) == projects


@pytest.mark.parametrize(
    ("link", "names"),
    [("base", {"base", "base.json"}), ("x" * 300, {"base", "x" * 300, "base.json"})],
    ids=["loop", "name-too-long"],
)
def test_an_extends_name_typescript_cannot_stat_counts_and_the_next_one_is_read(
    tmp_path: Path, link: str, names: set[str]
) -> None:
    """TypeScript 5.9.3 passes over `base`, a link to itself or to a name too long for the
    filesystem, and reads `base.json`: the names on the way count, and a window that edits
    only `base.json` is a config change."""
    _write(tmp_path, "tsconfig.json", json.dumps({"extends": "./base"}))
    _write(tmp_path, "base.json", "{}")
    (tmp_path / "base").symlink_to(link)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert _extended_config(tmp_path / "tsconfig.json", "./base") == tmp_path / "base.json"
    assert _MOD.extended_configs(tmp_path).names == names
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"base.json\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr


def test_a_package_subpath_too_long_to_stat_reads_the_config_types_versions_maps_it_to(
    tmp_path: Path,
) -> None:
    """TypeScript 5.9.3 maps a subpath too long for the filesystem through the package's
    `typesVersions` to `real.json`: the subpath's own `package.json`, which no stat can
    read, is no file."""
    spec = "@org/config/" + "x" * 300
    _versioned_package(tmp_path, spec, {"typesVersions": {"*": {"*": ["./real.json"]}}})
    _write(tmp_path, "packages/config/real.json", "{}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    config = tmp_path / "apps/web/tsconfig.json"
    assert _extended_config(config, spec) == tmp_path / "node_modules/@org/config/real.json"
    assert {"packages/config/package.json", "packages/config/real.json"} <= (
        _MOD.extended_configs(tmp_path).names
    )


@pytest.mark.parametrize(
    "encode",
    [
        lambda text: b"\xef\xbb\xbf" + text.encode(),
        lambda text: b"\xff\xfe" + text.encode("utf-16-le"),
        # an odd last byte, which TypeScript drops
        lambda text: b"\xfe\xff" + text.encode("utf-16-be") + b"\n",
        # a byte that is no UTF-8, which TypeScript reads as U+FFFD
        lambda text: text.encode().replace(b"cafe", b"caf\xe9"),
        lambda text: b"// shared\n" + text.encode().removesuffix(b"}") + b",}",
    ],
    ids=["utf8-bom", "utf16le-bom", "utf16be-bom-odd-length", "not-utf8", "comment-trailing-comma"],
)
@pytest.mark.parametrize("file", ["tsconfig.json", "package.json"])
def test_a_config_or_manifest_is_read_as_typescript_reads_a_file(
    tmp_path: Path, file: str, encode: Any
) -> None:
    """TypeScript 5.9.3 (`tsc --showConfig`) reads a tsconfig and a `package.json` as its
    `sys.readFile` does, a UTF-16 byte order mark selecting that encoding, a UTF-8 one
    dropped and a byte that is no UTF-8 read as U+FFFD, and parses either with comments
    and trailing commas. A window that edits only `aliases.json`, which the tsconfig
    extends by path or through the `tsconfig` field of its directory's `package.json`,
    is a config change."""
    extends = "./aliases.json" if file == "tsconfig.json" else "."
    texts = {
        "tsconfig.json": {"extends": extends, "files": ["index.ts"], "description": "cafe"},
        "package.json": {"name": "app", "tsconfig": "./aliases.json", "description": "cafe"},
    }
    for name, data in texts.items():
        _write(tmp_path, name, json.dumps(data))
    (tmp_path / file).write_bytes(encode(json.dumps(texts[file])))
    _write(tmp_path, "aliases.json", json.dumps({"compilerOptions": {"paths": {"@/*": ["*"]}}}))
    _write(tmp_path, "index.ts", "export {};\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert "aliases.json" in _MOD.extended_configs(tmp_path).names
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"aliases.json\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + ["--changed-file-list", str(listed)],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr
    unreadable = b"caf\xe9" in (tmp_path / file).read_bytes()
    assert _MOD.load_tsconfig(tmp_path / file)["description"] == (
        "caf\ufffd" if unreadable else "cafe"
    )


def test_a_config_check_that_cannot_list_the_tsconfigs_exits_2_not_1(tmp_path: Path) -> None:
    """1 answers "no config changed", so a check that cannot answer says otherwise."""
    changed = tmp_path / "changed.txt"
    changed.write_bytes(b"README.md\0")
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path / "none")]
        + ["--changed-file-list", str(changed)],
        capture_output=True,
    )
    assert out.returncode == 2 and b"cannot follow the tsconfig extends chains" in out.stderr


def _commit(root: Path, message: str) -> str:
    """Commit `root`'s whole tree, a repository from the first call on, and return the
    commit."""
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _selected(
    root: Path, members: list[str], changed: str, *, base: str | None = None, deleted: bool = False
) -> list[str]:
    """`filter --umbrella` over `root`'s tracked tree for a window that changes `changed`
    alone, or deletes it, read from `base` when one is given (`hubs_at`)."""
    args = ["--umbrella", *(["--base", base] if base else []), "--", *members]
    listed_as = "--deleted-file-list" if deleted else "--changed-file-list"
    out = _run("filter", root, changed, *args, listed_as=listed_as)
    assert out.returncode == 0, out.stderr
    return [p for p in out.stdout.decode().split("\0") if p]


def _umbrella(*references: str) -> str:
    return json.dumps({"files": [], "references": [{"path": path} for path in references]})


_LEAF = json.dumps({"include": ["src"]})


def test_a_nested_umbrella_config_change_selects_every_member(tmp_path: Path) -> None:
    """A tsconfig in a member's ancestor directory that is a nested umbrella `discover`
    walked, which adds or removes members, counts as shared, as does a config the members
    extend: either selects them all. A member's own config still selects only that
    member, and a config no build reads, which the tree tells from a hub, selects none."""
    _write(tmp_path, "tsconfig.json", _umbrella("packages/app", "libs"))
    _write(tmp_path, "packages/app/tsconfig.json", _LEAF)
    _write(tmp_path, "libs/tsconfig.json", _umbrella("core", "util"))
    _write(tmp_path, "libs/tsconfig.base.json", json.dumps({"compilerOptions": {}}))
    for lib in ("core", "util"):
        config = {"extends": "../tsconfig.base.json", "include": ["src"]}
        _write(tmp_path, f"libs/{lib}/tsconfig.json", json.dumps(config))
    _write(tmp_path, "tools/tsconfig.json", _LEAF)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["packages/app", "libs/core", "libs/util"]
    _commit(tmp_path, "init")
    assert _selected(tmp_path, projects, "libs/tsconfig.json") == projects
    assert _selected(tmp_path, projects, "libs/tsconfig.base.json") == projects
    assert _selected(tmp_path, projects, "libs/core/tsconfig.json") == ["libs/core"]
    assert _selected(tmp_path, projects, "tools/tsconfig.json") == []


def test_a_sibling_umbrella_change_selects_every_member(tmp_path: Path) -> None:
    """A referenced member need not sit below the umbrella's directory: a root
    config may reference `configs/tsconfig.json`, whose own references name
    sibling directories. Changing only that file adds and removes members
    (discovery walks `[a, b]`, then `[b, c]`), yet no member is under `configs/`,
    so no member owns it: as a hub it keeps the full set, and the rebuild covers
    the member that entered and the one that left."""
    _write(tmp_path, "tsconfig.json", _umbrella("configs"))
    _write(tmp_path, "configs/tsconfig.json", _umbrella("../a", "../b"))
    for member in ("a", "b", "c"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    assert discover_umbrella_projects(tmp_path) == ["a", "b"]
    base = _commit(tmp_path, "base")
    # The window changes only the sibling umbrella; a [] selection would leave
    # the departing member live and miss the entering one.
    assert _selected(tmp_path, ["a", "b"], "configs/tsconfig.json") == ["a", "b"]
    _write(tmp_path, "configs/tsconfig.json", _umbrella("../b", "../c"))
    assert discover_umbrella_projects(tmp_path) == ["b", "c"]
    _commit(tmp_path, "head")
    assert _selected(tmp_path, ["b", "c"], "configs/tsconfig.json", base=base) == ["b", "c"]


def test_a_member_stop_config_selects_only_its_member(tmp_path: Path) -> None:
    """A member's own config is the one config `discover` read and stopped at
    for that member: a leaf's change adds and removes no member, so it selects
    only that member. A deeper config in the member's directory that the root
    names is one discovery expanded through, and selects them all."""
    _write(tmp_path, "tsconfig.json", _umbrella("packages/app", "libs/core", "libs/core/tools"))
    _write(tmp_path, "packages/app/tsconfig.json", _LEAF)
    _write(tmp_path, "libs/core/tsconfig.json", _LEAF)
    _write(tmp_path, "libs/core/tools/tsconfig.json", _umbrella("../../util"))
    _write(tmp_path, "libs/util/tsconfig.json", _LEAF)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["packages/app", "libs/core", "libs/util"]
    _commit(tmp_path, "init")
    assert _selected(tmp_path, projects, "libs/core/tsconfig.json") == ["libs/core"]
    assert _selected(tmp_path, projects, "libs/core/tools/tsconfig.json") == projects


def test_an_explicit_file_member_stop_config_selects_only_that_member(tmp_path: Path) -> None:
    """A member named by its config file has that file as its stop config:
    changing it selects only that member, and a sibling member is untouched. The
    config beside it that it extends counts with what the members extend, which may
    be another member's too, so it keeps the full set."""
    _write(tmp_path, "tsconfig.json", _umbrella("packages/app/tsconfig.build.json", "libs/core"))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps({"compilerOptions": {}}))
    build = {"extends": "./tsconfig.json", "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.build.json", json.dumps(build))
    _write(tmp_path, "libs/core/tsconfig.json", _LEAF)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["packages/app/tsconfig.build.json", "libs/core"]
    _commit(tmp_path, "init")
    assert _selected(tmp_path, projects, "packages/app/tsconfig.build.json") == [
        "packages/app/tsconfig.build.json"
    ]
    assert _selected(tmp_path, projects, "packages/app/tsconfig.json") == projects


def test_a_config_change_in_another_path_spelling_keeps_the_full_set(tmp_path: Path) -> None:
    """Changed paths are normalized before matching: a leading `./` or a
    backslash does not let a hub's change past the full set."""
    _write(tmp_path, "tsconfig.json", _umbrella("libs/core", "libs/core/tools"))
    _write(tmp_path, "libs/core/tsconfig.json", _LEAF)
    _write(tmp_path, "libs/core/tools/tsconfig.json", _umbrella("../../util"))
    _write(tmp_path, "libs/util/tsconfig.json", _LEAF)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["libs/core", "libs/util"]
    _commit(tmp_path, "init")
    for spelling in ("./libs/core/tools/tsconfig.json", "libs\\core\\tools\\tsconfig.json"):
        assert _selected(tmp_path, projects, spelling) == projects, spelling


def test_a_member_directory_named_like_a_config_selects_that_member(tmp_path: Path) -> None:
    """A member *directory* named `x.json` is a member, not an explicit file:
    discovery reads `x.json/tsconfig.json`, and its change selects that member:
    never a missed member."""
    _write(tmp_path, "tsconfig.json", _umbrella("x.json", "y"))
    _write(tmp_path, "x.json/tsconfig.json", _LEAF)
    _write(tmp_path, "y/tsconfig.json", _LEAF)
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["x.json", "y"]
    _commit(tmp_path, "init")
    assert _selected(tmp_path, projects, "x.json/tsconfig.json") == ["x.json"]


def test_a_package_json_above_a_member_selects_the_member_it_scopes(tmp_path: Path) -> None:
    """TypeScript 5.9.3 reads a file's `type`, `imports` and self-named `exports` from the
    nearest `package.json` above it: with NodeNext, `pkg/app/a.ts` imports `#shared`
    through `pkg/package.json`, and retargeting it from `./app/one.js` to `./app/two.js`
    moves the import (`tsc --traceResolution`). The window selects `pkg/app`, not `lib`,
    and so does one that deletes the manifest, which was nearest at the base. With a
    `package.json` of its own in `pkg/app`, the one above it selects none."""
    node = {"module": "nodenext", "moduleResolution": "nodenext", "noEmit": True}
    leaf = json.dumps({"compilerOptions": node, "include": ["."]})
    _write(tmp_path, "package.json", json.dumps({"name": "root", "private": True}))
    _write(tmp_path, "tsconfig.json", _umbrella("pkg/app", "lib"))
    for member in ("pkg/app", "lib"):
        _write(tmp_path, f"{member}/tsconfig.json", leaf)
    _write(tmp_path, "pkg/app/a.ts", 'import { v } from "#shared";\nexport const w = v;\n')
    _write(tmp_path, "pkg/app/one.ts", "export const v = 1;\n")
    _write(tmp_path, "pkg/app/two.ts", 'export const v = "two";\n')
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["pkg/app", "lib"]

    def manifest(target: str) -> None:
        imports = {"#shared": target}
        _write(tmp_path, "pkg/package.json", json.dumps({"type": "module", "imports": imports}))

    manifest("./app/one.js")
    base = _commit(tmp_path, "base")
    manifest("./app/two.js")
    head = _commit(tmp_path, "head")
    assert _selected(tmp_path, projects, "pkg/package.json", base=base) == ["pkg/app"]
    (tmp_path / "pkg/package.json").unlink()
    _commit(tmp_path, "delete")
    assert _selected(tmp_path, projects, "pkg/package.json", base=head, deleted=True) == ["pkg/app"]
    _write(tmp_path, "pkg/app/package.json", json.dumps({"type": "module"}))
    base = _commit(tmp_path, "own")
    manifest("./app/one.js")
    _commit(tmp_path, "shadowed")
    assert _selected(tmp_path, projects, "pkg/package.json", base=base) == []


def test_a_linked_package_json_selects_by_the_file_it_names(tmp_path: Path) -> None:
    """`pkg/package.json` may be a link to `pkg/manifest.json`, which TypeScript reads
    through it: retargeting `#shared` in `manifest.json` alone moves the import of
    `pkg/app/a.ts` from `one.ts` to `two.ts` (TypeScript 5.9.3), and the window lists
    only `pkg/manifest.json`. It counts as a change of the manifest the link names: it
    selects `pkg/app`, the member that manifest is nearest to, and the config check
    counts it. A root `package.json` linked the same way keeps the full set."""
    node = {"module": "nodenext", "moduleResolution": "nodenext", "noEmit": True}
    leaf = json.dumps({"compilerOptions": node, "include": ["."]})
    _write(tmp_path, "root.json", json.dumps({"name": "root", "private": True}))
    (tmp_path / "package.json").symlink_to("root.json")
    _write(tmp_path, "tsconfig.json", _umbrella("pkg/app", "lib"))
    for member in ("pkg/app", "lib"):
        _write(tmp_path, f"{member}/tsconfig.json", leaf)
    _write(tmp_path, "pkg/app/a.ts", 'import { v } from "#shared";\nexport const w = v;\n')
    _write(tmp_path, "pkg/app/one.ts", "export const v = 1;\n")
    _write(tmp_path, "pkg/app/two.ts", 'export const v = "two";\n')
    _write(tmp_path, "lib/l.ts", "export const l = 1;\n")
    (tmp_path / "pkg/package.json").symlink_to("manifest.json")
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["pkg/app", "lib"]

    def manifest(target: str) -> None:
        imports = {"#shared": target}
        _write(tmp_path, "pkg/manifest.json", json.dumps({"type": "module", "imports": imports}))

    manifest("./app/one.js")
    base = _commit(tmp_path, "base")
    manifest("./app/two.js")
    _commit(tmp_path, "head")
    assert _selected(tmp_path, projects, "pkg/manifest.json", base=base) == ["pkg/app"]
    assert _run("has-config", tmp_path, "pkg/manifest.json", "--", *projects).returncode == 0
    assert _selected(tmp_path, projects, "root.json", base=base) == projects


def test_exports_moved_reads_a_reordered_condition_and_not_a_version_bump(tmp_path: Path) -> None:
    """The workspace rewrite takes the first target of an `exports` object no standard
    condition matches, so reordering its keys moves the alias; a version bump moves none."""

    def manifest(exports: dict[str, Any], version: str = "1.0.0") -> None:
        data = {"name": "@x/lib", "version": version, "exports": {".": exports}}
        _write(tmp_path, "packages/lib/package.json", json.dumps(data))

    manifest({"browser": "./dist/a.js", "worker": "./dist/b.js"})
    base = _commit(tmp_path, "base")
    changed = ["packages/lib/package.json"]
    manifest({"browser": "./dist/a.js", "worker": "./dist/b.js"}, version="1.0.1")
    assert _MOD.exports_moved(tmp_path, base, changed) is False
    manifest({"worker": "./dist/b.js", "browser": "./dist/a.js"})
    assert _MOD.exports_moved(tmp_path, base, changed) is True


def test_the_manifest_checks_read_a_package_json_past_its_byte_order_mark(tmp_path: Path) -> None:
    """`packages/b`'s `package.json`, beside its `tsconfig.json`, starts with a UTF-8 byte
    order mark, which the compiler and the rewrite read past (`scip_ts_paths.manifest`):
    a window that bumps its version moves nothing, one that retargets its `exports` moves
    an import of the package, and one that drops its name drops the workspace member."""
    _write(tmp_path, "package.json", json.dumps({"name": "root", "workspaces": ["packages/*"]}))
    _write(tmp_path, "packages/b/tsconfig.json", json.dumps({"include": ["."]}))
    path, changed = tmp_path / "packages/b/package.json", ["packages/b/package.json"]

    def manifest(**fields: Any) -> None:
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps(fields).encode())

    manifest(name="b", version="1.0.0", exports="./dist/a.js")
    base = _commit(tmp_path, "base")
    manifest(name="b", version="1.0.1", exports="./dist/a.js")
    assert not _MOD.exports_moved(tmp_path, base, changed)
    assert not _MOD.workspace_moved(tmp_path, base, changed)
    manifest(name="b", version="1.0.0", exports="./dist/b.js")
    assert _MOD.exports_moved(tmp_path, base, changed)
    manifest(version="1.0.0", exports="./dist/a.js")
    assert _MOD.workspace_moved(tmp_path, base, changed)


def test_the_manifest_checks_read_a_package_json_with_comments_and_a_trailing_comma(
    tmp_path: Path,
) -> None:
    """`packages/b`'s `package.json`, beside its `tsconfig.json`, holds a comment and a
    trailing comma, which the compiler and the rewrite read past
    (`scip_ts_paths.manifest`): a window that bumps its version moves nothing, one that
    retargets its `exports` moves an import of the package, and one that drops its name
    drops the workspace member."""
    _write(tmp_path, "package.json", json.dumps({"name": "root", "workspaces": ["packages/*"]}))
    _write(tmp_path, "packages/b/tsconfig.json", json.dumps({"include": ["."]}))
    path, changed = tmp_path / "packages/b/package.json", ["packages/b/package.json"]

    def manifest(**fields: Any) -> None:
        path.write_text("// the package\n" + json.dumps(fields, indent=2)[:-2] + ",\n}\n")

    manifest(name="b", version="1.0.0", exports="./dist/a.js")
    base = _commit(tmp_path, "base")
    manifest(name="b", version="1.0.1", exports="./dist/a.js")
    assert not _MOD.exports_moved(tmp_path, base, changed)
    assert not _MOD.workspace_moved(tmp_path, base, changed)
    manifest(name="b", version="1.0.0", exports="./dist/b.js")
    assert _MOD.exports_moved(tmp_path, base, changed)
    manifest(version="1.0.0", exports="./dist/a.js")
    assert _MOD.workspace_moved(tmp_path, base, changed)


# texts TypeScript reads a value from past what JSON does not take: comments, each line
# comment ended by one of the line terminators the compiler's scanner reads, trailing
# commas, and whitespace it reads as such; a string's `,}` and `//` stay as written
_JSONC_TEXTS = [
    '{"name": "@x/lib", "exports": "./a.js"}',
    '{ // c\n "name": "@x/lib",\n}',
    '{ // c\r "name": "@x/lib"\r}',
    '{ // c  "name": "@x/lib", // d }',
    '{ /* c */ "name": "@x/lib", "files": ["a",], }',
    '{ "name":\v"@x/lib"\f,﻿}',
    '{"name": "@x/a,}", // c\n "main": "./a//b.js",}',
    # no JSON value TypeScript reads, which it reads as `{}`, a scope that names nothing
    '{"name": "@x/lib", "weight": NaN}',
    '{"name": "@x/lib", "weight": Infinity, }',
    '{ // c\n "name": "@x/lib", "weight": -Infinity}',
]


def test_a_package_json_and_a_config_read_as_typescript_reads_them(
    tmp_path: Path, ts_compiler: str
) -> None:
    """The rewrite reads a `package.json` (`scip_ts_paths.manifest`), and the harness a
    config (`load_tsconfig`), through one reader, which reads each of these texts to the
    value TypeScript's `readJson` reads from it; one that holds no JSON value it reads,
    `NaN` or `Infinity` among them, is `{}` for both: a package scope that names nothing,
    and a config the harness cannot read."""
    script = (
        "const ts = require(process.argv[1]);"
        "const texts = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "process.stdout.write(JSON.stringify("
        "texts.map(text => ts.readJson('/p/package.json', {readFile: () => text}))));"
    )
    typescript = str(Path(ts_compiler) / "typescript")
    out = subprocess.run(
        ["node", "-e", script, typescript],
        input=json.dumps(_JSONC_TEXTS),
        capture_output=True,
        text=True,
        check=True,
    )
    rewrite = _MOD._rewrite()
    for text, read in zip(_JSONC_TEXTS, json.loads(out.stdout), strict=True):
        (tmp_path / "tsconfig.json").write_bytes(text.encode())
        (tmp_path / "package.json").write_bytes(text.encode())
        try:
            config = _MOD.load_tsconfig(tmp_path / "tsconfig.json")
        except ValueError:  # no JSON
            config = {}
        scope = [data for _name, _dir, data in rewrite.package_scopes(tmp_path)]
        assert (scope, config) == ([read], read), text


@pytest.mark.parametrize(
    "field",
    [{"typings": "./src/two.ts"}, {"typesVersions": {"*": {"*": ["./src/two.ts"]}}}],
    ids=["typings", "typesVersions"],
)
def test_exports_moved_reads_the_fields_the_compiler_resolves_a_package_by(
    tmp_path: Path, field: dict[str, Any]
) -> None:
    """Where the compiler resolves `@x/lib` itself, through the workspace's link in
    node_modules, it reads `typings` and `typesVersions` beside `exports` and `types`:
    retargeting either moves an import of the package."""
    path = tmp_path / "packages/lib/package.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"name": "@x/lib", "typings": "./src/index.ts"}))
    base = _commit(tmp_path, "base")
    path.write_text(json.dumps({"name": "@x/lib", "typings": "./src/index.ts", **field}))
    assert _MOD.exports_moved(tmp_path, base, ["packages/lib/package.json"]) is True


def test_exports_moved_reads_a_directory_manifest_that_names_no_package(tmp_path: Path) -> None:
    """A relative import of `packages/lib/src` resolves by the `main` of the directory's
    `package.json`, which names no package: retargeting it moves the import, and a version
    bump, or a manifest added with no field the compiler resolves by, moves none."""
    path = tmp_path / "packages/lib/src/package.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"main": "./b.ts"}))
    base = _commit(tmp_path, "base")
    changed = ["packages/lib/src/package.json"]
    path.write_text(json.dumps({"main": "./b.ts", "version": "1.0.1"}))
    assert _MOD.exports_moved(tmp_path, base, changed) is False
    path.write_text(json.dumps({"main": "./c.ts"}))
    assert _MOD.exports_moved(tmp_path, base, changed) is True
    (tmp_path / "packages/app/package.json").parent.mkdir(parents=True)
    (tmp_path / "packages/app/package.json").write_text(json.dumps({"private": True}))
    assert _MOD.exports_moved(tmp_path, base, ["packages/app/package.json"]) is False


def test_a_package_is_linked_by_any_node_modules_entry_on_the_way_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the paths rewrite the compiler can resolve `@x/lib` from `packages/app`
    through a `node_modules/@x/lib` in its directory or above it that leads to
    `packages/lib` (`_Links.up`): the root's link counts whatever lies nearer, a dangling
    link or a copy of a published version the compiler may pass over for want of types,
    and a nearer copy alone does not. Each `node_modules`, and its `@x`, is listed once."""
    root, lib = tmp_path.resolve(), tmp_path.resolve() / "packages/lib"
    app, other = root / "packages/app", root / "packages/other"
    _write(lib, "package.json", json.dumps({"name": "@x/lib"}))
    packages: list[tuple[str, Path, dict[str, Any]]] = [
        ("@x/lib", lib, {}),
        ("@x/other", other, {}),
    ]
    dots = _MOD._DotWalks(root, _MOD._rewrite(), [])  # no dot-directory here
    (app / "node_modules/@x").mkdir(parents=True)
    assert _MOD._Links(root, [app], packages, dots, []).up(str(app)) == frozenset()
    (root / "node_modules/@x").mkdir(parents=True)
    (root / "node_modules/@x/lib").symlink_to("../../packages/lib")
    (app / "node_modules/@x/lib").symlink_to("../../missing")
    listed: list[str] = []
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path: listed.append(path) or listdir(path))
    links = _MOD._Links(root, [root, app], packages, dots, [])
    assert links.up(str(app)) == {lib}
    assert links.up(str(root / "packages/web")) == {lib}
    assert listed and len(listed) == len(set(listed))
    (app / "node_modules/@x/lib").unlink()
    _write(app, "node_modules/@x/lib/package.json", json.dumps({"name": "@x/lib"}))
    assert _MOD._Links(root, [root, app], packages, dots, []).up(str(app)) == {lib}
    (root / "node_modules/@x/lib").unlink()
    assert _MOD._Links(root, [root, app], packages, dots, []).up(str(app)) == frozenset()


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("root_name", [{"name": "root"}, {}], ids=["named-root", "unnamed-root"])
def test_a_link_in_a_package_a_root_config_includes_counts_for_its_files(
    tmp_path: Path, rewrite: bool, root_name: dict[str, str]
) -> None:
    """A pnpm workspace whose root `tsconfig.json` includes `packages/*/src` under NodeNext
    and `[".native", ""]`, and no `node_modules` at the root: pnpm links `@x/lib` into
    `packages/app/node_modules` alone, and `app/src/a.ts` imports `@x/lib` through it, from
    its own directory up (tsc 5.9.3). Adding `lib`'s `src/index.native.ts` moves the import,
    which the config check counts with no member list, with the rewrite or without it,
    whether the root's `package.json` names a package or not."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "package.json", json.dumps({**root_name, "private": True}))
    _write(tmp_path, "pnpm-workspace.yaml", "packages:\n  - packages/*\n")
    lib = {"name": "@x/lib", "exports": {".": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    app = {"name": "@x/app", "dependencies": {"@x/lib": "workspace:*"}}
    _write(tmp_path, "packages/app/package.json", json.dumps(app))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "tsconfig.json", json.dumps({**config, "include": ["packages/*/src"]}))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/src/a.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    (tmp_path / "packages/app/node_modules/@x").mkdir(parents=True)
    (tmp_path / "packages/app/node_modules/@x/lib").symlink_to("../../../lib")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = "packages/lib/src/index.native.ts"
    assert _MOD.sources_moved(tmp_path, base, [added], [], [], paths=rewrite)
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added, "--base", base, "--discovered", *paths)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("where", [".storybook", ".storybook/addons"], ids=["head", "below-head"])
@pytest.mark.parametrize(
    "include", [".storybook/**/*", "**/.storybook/**/*"], ids=["named", "named-past-a-wildcard"]
)
def test_a_link_in_a_dot_directory_a_config_includes_counts_for_its_files(
    tmp_path: Path, rewrite: bool, where: str, include: str
) -> None:
    """`app`'s config includes `include`, which names a dot-directory the walk of the
    package scopes does not go into, by its path or by a component past a wildcard, under
    NodeNext and `[".native", ""]`. A file there imports `@x/lib` through a
    `node_modules/@x/lib` beside it, in `.storybook` or below it, that leads to `lib`
    (tsc 5.9.3), so adding `lib`'s `src/index.native.ts` moves the import, with the
    rewrite or without it, which the config check counts."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    lib = {"name": "@x/lib", "exports": {".": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    config["include"] = ["src", include]
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    use = 'import { f } from "@x/lib";\nexport { f };\n'
    _write(tmp_path, f"packages/app/{where}/main.ts", use)
    (tmp_path / f"packages/app/{where}/node_modules/@x").mkdir(parents=True)
    to = os.path.relpath(
        tmp_path / "packages/lib", tmp_path / f"packages/app/{where}/node_modules/@x"
    )
    (tmp_path / f"packages/app/{where}/node_modules/@x/lib").symlink_to(to)
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = "packages/lib/src/index.native.ts"
    assert _MOD.sources_moved(tmp_path, base, [added], [], ["packages/app"], paths=rewrite)
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    ("include", "link", "real", "modules"),
    [
        (".storybook/**/*", ".storybook", "shared/sb", "shared/sb"),
        ("vendor/.storybook/**/*", "vendor", "shared/vendor", "shared/vendor/.storybook"),
        (".storybook/**/*", ".storybook", "shared/sb", "shared/sb/src"),
    ],
    ids=["dot-directory-link", "plain-link-above-it", "node-modules-below-it"],
)
def test_a_link_in_a_dot_directory_a_config_includes_through_a_link_counts_for_its_files(
    tmp_path: Path, include: str, link: str, real: str, modules: str
) -> None:
    """`app`'s config includes `include`, which names a dot-directory inside `app`
    through `link`, a link to `real` in the checkout, under NodeNext and
    `[".native", ""]`. `src/use.ts` there imports `@x/lib` through a
    `node_modules/@x/lib` in `modules`, the dot-directory or a directory below it, that
    leads to `lib` (tsc 5.9.3), so adding `lib`'s `src/index.native.ts` moves the import,
    which the config check counts without the rewrite, reading that `node_modules`
    through the link."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    lib = {"name": "@x/lib", "type": "module", "exports": {".": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    config["include"] = ["src", include]
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    dot = real if link == ".storybook" else f"{real}/.storybook"
    _write(tmp_path, f"{dot}/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    (tmp_path / modules / "node_modules/@x").mkdir(parents=True)
    to = os.path.relpath(tmp_path / "packages/lib", tmp_path / modules / "node_modules/@x")
    (tmp_path / modules / "node_modules/@x/lib").symlink_to(to)
    (tmp_path / "packages/app" / link).symlink_to(f"../../{real}")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = "packages/lib/src/index.native.ts"
    out = _run("has-config", tmp_path, added, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize(
    "specs",
    [
        {"include": ["src", ".storybook/**/*"]},
        {"include": ["src", ".storybook/src/**/*"]},
        {"include": ["src", "**/.storybook/**/*"]},
        {"include": ["src", ".*/**/*"]},
        {"include": ["src"], "files": [".storybook/src/use.ts"]},
    ],
    ids=["head", "below-the-scope", "named-past-a-wildcard", "dot-wildcard", "files"],
)
def test_a_hash_import_in_a_dot_directory_a_config_includes_reads_the_package_json_there(
    tmp_path: Path, rewrite: bool, specs: dict[str, list[str]]
) -> None:
    """`app`'s NodeNext config, under `[".native", ""]`, includes `src` and takes
    `.storybook/src/use.ts` by `specs`: an `include` entry that names `.storybook` or a
    directory below it, or one a component of which that begins with a dot matches it, as
    `**/.storybook/**/*` and `.*/**/*` do, or a `files` entry. `.storybook/package.json`,
    in a dot-directory the walk of the package scopes does not go into, maps `#feature`
    to `./src/index.js`, and `use.ts` imports `#feature`, which the compiler resolves by
    that `package.json`, the file's nearest: adding `.storybook/src/index.native.ts` moves
    the import from `index.ts` (tsc 5.9.3), which the config check counts, with the
    rewrite or without it."""
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}, **specs}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    storybook = {"type": "module", "imports": {"#feature": "./src/index.js"}}
    _write(tmp_path, "packages/app/.storybook/package.json", json.dumps(storybook))
    _write(tmp_path, "packages/app/.storybook/src/index.ts", "export const f = 1;\n")
    use = 'import { f } from "#feature";\nexport { f };\n'
    _write(tmp_path, "packages/app/.storybook/src/use.ts", use)
    base = _commit(tmp_path, "base")
    added = "packages/app/.storybook/src/index.native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "native")
    assert _MOD.sources_moved(tmp_path, base, [added], [], ["packages/app"], paths=rewrite)
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("where", [".storybook", "tools"], ids=["dot-directory", "plain"])
@pytest.mark.parametrize(
    ("reach", "moves"),
    [("import", True), ("unread-extends", True), ("outside", False)],
    ids=["imported", "unread-extends", "outside-the-config"],
)
def test_a_hash_import_in_a_scope_a_config_s_directory_holds_counts_however_its_file_joins(
    tmp_path: Path, where: str, reach: str, moves: bool
) -> None:
    """`app`'s NodeNext config, under `[".native", ""]`, includes `src`, and
    `<where>/package.json` in `app`, a dot-directory the walk of the package scopes does
    not go into or a plain one, maps `#feature` to `./src/index.js`, which
    `<where>/src/use.ts` imports. The file joins the program through `src/a.ts`'s export
    from it, or through the include of the base config `app`'s config extends by `app`'s
    own `#base` import, which the check cannot follow, and the compiler resolves the import
    by that `package.json` (tsc 5.9.3): adding `<where>/src/index.native.ts` moves it,
    which the config check counts, in a dot-directory as in a plain one. The same scope
    beside `app`, which no config reaches, moves nothing."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    options["moduleSuffixes"] = [".native", ""]
    app: dict[str, Any] = {"name": "@x/app"}
    config: dict[str, Any] = {"compilerOptions": options, "include": ["src"]}
    if reach == "unread-extends":
        app["imports"] = {"#base": "@x/tsconfig/base.json"}
        config = {"extends": "#base"}
        shared = {"compilerOptions": options, "include": ["${configDir}/src"]}
        shared["include"].append(f"${{configDir}}/{where}/**/*")
        installed = "packages/app/node_modules/@x/tsconfig"
        _write(tmp_path, f"{installed}/package.json", json.dumps({"name": "@x/tsconfig"}))
        _write(tmp_path, f"{installed}/base.json", json.dumps(shared))
    _write(tmp_path, "packages/app/package.json", json.dumps(app))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    a = f'export {{ f }} from "../{where}/src/use.js";\n' if reach == "import" else ""
    _write(tmp_path, "packages/app/src/a.ts", a + "export const a = 1;\n")
    scope = f"packages/{where}" if reach == "outside" else f"packages/app/{where}"
    feature = {"type": "module", "imports": {"#feature": "./src/index.js"}}
    _write(tmp_path, f"{scope}/package.json", json.dumps(feature))
    _write(tmp_path, f"{scope}/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, f"{scope}/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = f"{scope}/src/index.native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "native")
    out = _run("has-config", tmp_path, added, "--base", base, "packages/app")
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("where", [".storybook", "tools"], ids=["dot-directory", "plain"])
@pytest.mark.parametrize(
    "case", ["link-in-the-scope", "node-modules-by-name", "node-modules-by-hash-import"]
)
def test_a_file_a_config_imports_from_a_dot_directory_resolves_as_in_a_plain_one(
    tmp_path: Path, where: str, case: str
) -> None:
    """`app`'s NodeNext config, under `[".native", ""]`, includes `src`, whose `a.ts`
    exports from `<where>/src/use.ts`, in `app`, a dot-directory the walk of the package
    scopes does not go into or a plain one. `use.ts` imports `#feature`, which
    `<where>/package.json` maps to `./shared/index.js` through `<where>/shared`, a link
    to `app`'s `src/shared`; or `@x/lib`, or `#dep`, which the `package.json` maps to
    `@x/lib`, through `<where>/node_modules/@x/lib`, a link to `lib`. Adding
    `src/shared/index.native.ts`, or `lib`'s `src/index.native.ts`, moves the import
    (tsc 5.9.3), in a dot-directory as in a plain one, which the config check counts."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    config["include"] = ["src"]
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", f'export {{ f }} from "../{where}/src/use.js";\n')
    scope = tmp_path / "packages/app" / where
    spec = {"link-in-the-scope": "#feature", "node-modules-by-name": "@x/lib"}.get(case, "#dep")
    _write(scope, "src/use.ts", f'import {{ f }} from "{spec}";\nexport {{ f }};\n')
    imports = {"#feature": "./shared/index.js", "#dep": "@x/lib"}
    _write(scope, "package.json", json.dumps({"type": "module", "imports": imports}))
    if case == "link-in-the-scope":
        _write(tmp_path, "packages/app/src/shared/index.ts", "export const f = 1;\n")
        (scope / "shared").symlink_to("../src/shared")
        added = "packages/app/src/shared/index.native.ts"
    else:
        lib = {"name": "@x/lib", "type": "module", "exports": {".": "./src/index.js"}}
        _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
        _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
        (scope / "node_modules/@x").mkdir(parents=True)
        (scope / "node_modules/@x/lib").symlink_to("../../../../lib")
        added = "packages/lib/src/index.native.ts"
    base = _commit(tmp_path, "base")
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "native")
    out = _run("has-config", tmp_path, added, "--base", base, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    "include",
    [
        "../../../**/.storybook/**/*",
        "../../../outside/.storybook/**/*",
        "../../.up/outside/.storybook/**/*",
        "../../up/outside/.storybook/**/*",
        "../../.up/**/*",
    ],
    ids=["above", "beside", "through-a-dot-link", "through-a-plain-link", "the-link"],
)
def test_the_config_check_walks_no_directory_outside_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include: str
) -> None:
    """`app`'s config includes `include`, which reaches the directory above the checkout,
    beside which `outside/.storybook` lies, by its path or through `.up` or `up`, links
    at the checkout's root to that directory. The check reads no file outside the
    checkout but its `node_modules` chain, so a window that adds `src/g.ts` walks no
    directory there: a directory that holds the checkout reads the dot-directories the
    walk of its package scopes records, and one that lies outside it, as its real path
    says, none."""
    repo = tmp_path / "repo"
    _write(tmp_path, "outside/.storybook/deep/use.ts", "export const a = 1;\n")
    config = {"compilerOptions": _NATIVE, "include": ["src", include]}
    _write(repo, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(repo, "packages/app/tsconfig.json", json.dumps(config))
    _write(repo, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(repo, ".storybook/main.ts", "export const m = 1;\n")
    (repo / ".up").symlink_to("..")
    (repo / "up").symlink_to("..")
    base = _commit(repo, "base")
    added = "packages/app/src/g.ts"
    _write(repo, added, "export const g = 1;\n")
    _commit(repo, "g")
    walked: list[str] = []
    walk = os.walk
    monkeypatch.setattr(os, "walk", lambda top, *a, **k: walked.append(top) or walk(top, *a, **k))
    assert not _MOD.sources_moved(repo, base, [added], [], ["packages/app"])
    assert walked and all(Path(top).resolve().is_relative_to(repo.resolve()) for top in walked)


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("where", [".storybook", "sb"], ids=["dot-directory", "plain"])
def test_a_link_to_a_package_in_a_dot_directory_counts_as_one_to_a_plain_one(
    tmp_path: Path, rewrite: bool, where: str
) -> None:
    """`app`'s `src/a.ts` imports `@x/sb` through `app`'s `node_modules/@x/sb`, a link to
    the package `<where>` at the checkout's root, in a dot-directory the walk of the
    package scopes does not go into or in a plain one, which exports `./src/index.js`.
    Under NodeNext and `[".native", ""]` adding `<where>/src/index.native.ts` moves the
    import (tsc 5.9.3), with the rewrite, which writes no alias of a package in a
    dot-directory, or without it, which the config check counts."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    sb = {"name": "@x/sb", "type": "module", "exports": {".": "./src/index.js"}}
    _write(tmp_path, f"{where}/package.json", json.dumps(sb))
    _write(tmp_path, f"{where}/src/index.ts", "export const f = 1;\n")
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", 'export { f } from "@x/sb";\n')
    (tmp_path / "packages/app/node_modules/@x").mkdir(parents=True)
    (tmp_path / "packages/app/node_modules/@x/sb").symlink_to(f"../../../../{where}")
    base = _commit(tmp_path, "base")
    added = f"{where}/src/index.native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "native")
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/app")
    assert out.returncode == 0, out.stderr


def test_the_config_check_counts_a_linked_package_s_earlier_source_without_the_rewrite(
    tmp_path: Path,
) -> None:
    """With no member list and the paths rewrite off, `packages/app` resolves `@x/lib`
    through the root's `node_modules/@x/lib`, a link to `packages/lib`, by its export
    `./src/index.js`: adding `src/index.ts` beside `src/index.tsx` moves the import, and
    the config check counts the window. Without the link it counts none."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": {".": "./src/index.js"}}))
    _write(lib, "src/index.tsx", "export const b = 1;\n")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(tmp_path, "base")
    _write(lib, "src/index.ts", "export const b = 2;\n")
    _commit(tmp_path, "an earlier source")
    added = "packages/lib/src/index.ts"
    assert _run("has-config", tmp_path, added, "--base", base).returncode == 0
    (tmp_path / "node_modules/@x/lib").unlink()
    assert _run("has-config", tmp_path, added, "--base", base).returncode == 1


def test_exports_moved_reads_a_linked_manifest_at_the_base_through_its_link(
    tmp_path: Path,
) -> None:
    """`packages/lib/package.json` is a link to `manifest.txt` at both ends of the window,
    and `packages/web` a link to the directory `apps/web`, as TypeScript reads them: a
    version bump in `manifest.txt` or in `apps/web/package.json` moves no export, and a
    retarget does. One whose link at the base leads to nothing moves one, and one the base
    does not hold is compared as added."""
    lib = tmp_path / "packages/lib"
    lib.mkdir(parents=True)
    (lib / "package.json").symlink_to("manifest.txt")
    (tmp_path / "apps/web").mkdir(parents=True)
    (tmp_path / "packages/web").symlink_to("../apps/web")
    (tmp_path / "packages/gone").mkdir()
    (tmp_path / "packages/gone/package.json").symlink_to("missing.txt")

    def manifest(path: Path, name: str, target: str, version: str = "1.0.0") -> None:
        path.write_text(json.dumps({"name": name, "version": version, "exports": {".": target}}))

    manifest(lib / "manifest.txt", "@x/lib", "./dist/a.js")
    manifest(tmp_path / "apps/web/package.json", "@x/web", "./dist/a.js")
    base = _commit(tmp_path, "base")
    changed = ["packages/lib/manifest.txt", "packages/lib/package.json"]
    web = ["packages/web/package.json"]
    manifest(lib / "manifest.txt", "@x/lib", "./dist/a.js", version="1.0.1")
    manifest(tmp_path / "apps/web/package.json", "@x/web", "./dist/a.js", version="1.0.1")
    assert _MOD.exports_moved(tmp_path, base, changed) is False
    assert _MOD.exports_moved(tmp_path, base, web) is False
    manifest(lib / "manifest.txt", "@x/lib", "./dist/b.js")
    manifest(tmp_path / "apps/web/package.json", "@x/web", "./dist/b.js")
    assert _MOD.exports_moved(tmp_path, base, changed) is True
    assert _MOD.exports_moved(tmp_path, base, web) is True
    assert _MOD.exports_moved(tmp_path, base, ["packages/gone/package.json"]) is True
    (tmp_path / "packages/new").mkdir()
    manifest(tmp_path / "packages/new/package.json", "@x/new", "./dist/a.js")
    assert _MOD.exports_moved(tmp_path, base, ["packages/new/package.json"]) is True


def _consumer(root: Path) -> None:
    """`packages/app`, a package whose `tsconfig.json` the workspace rewrite gives the
    aliases of each other package (`scip_ts_paths.received`)."""
    _write(root, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(root, "packages/app/tsconfig.json", json.dumps({"include": ["src"]}))


def test_sources_moved_reads_the_file_an_export_takes_at_each_end(tmp_path: Path) -> None:
    """The rewrite maps `./dist/index.js` to the first of `src/index.ts`, `src/index.js`
    and `src/index/index.ts` the package holds, so a window that moves `src/index.ts` to
    `src/index/index.ts` moves the alias, and so does one that adds `src/index.js`
    before it. One that adds or deletes a file the export reaches after the one it takes,
    or not at all, moves none, nor does an edit of the file it takes, which counts as
    added without a base. The config check counts a window that moves one where the
    rewrite runs."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "src/index.ts", "export const b = 1;\n")
    head = _commit(tmp_path, "base")
    (lib / "src/index").mkdir()
    (lib / "src/index.ts").rename(lib / "src/index/index.ts")
    base, head = head, _commit(tmp_path, "move")
    moved = ["packages/lib/src/index/index.ts"], ["packages/lib/src/index.ts"]
    assert _MOD.sources_moved(tmp_path, base, *moved) is True
    for name in ("index/index.tsx", "helper.ts"):
        _write(lib, f"src/{name}", "export const c = 1;\n")
        base, head = head, _commit(tmp_path, name)
        assert _MOD.sources_moved(tmp_path, base, [f"packages/lib/src/{name}"], []) is False
    (lib / "src/helper.ts").unlink()
    base, head = head, _commit(tmp_path, "no helper")
    assert _MOD.sources_moved(tmp_path, base, [], ["packages/lib/src/helper.ts"]) is False
    _write(lib, "src/index/index.ts", "export const b = 2;\n")
    base, head = head, _commit(tmp_path, "edit")
    edited = ["packages/lib/src/index/index.ts"]
    assert _MOD.sources_moved(tmp_path, base, edited, []) is False
    assert _MOD.sources_moved(tmp_path, None, edited, []) is True
    _write(lib, "src/index.js", "export const b = 3;\n")
    base, head = head, _commit(tmp_path, "index.js")
    added = "packages/lib/src/index.js"
    assert _MOD.sources_moved(tmp_path, base, [added], []) is True
    rewrite = ("--workspace-paths", "--base", base)
    assert _run("has-config", tmp_path, added, *rewrite).returncode == 0
    assert _run("has-config", tmp_path, added).returncode == 1
    (lib / "src/index.js").unlink()
    _write(lib, "src/helper.ts", "export const c = 1;\n")
    _commit(tmp_path, "helper")
    assert _run("has-config", tmp_path, "packages/lib/src/helper.ts", *rewrite).returncode == 1


def test_sources_moved_reads_the_entries_a_pattern_export_expands_over(tmp_path: Path) -> None:
    """`./features/*` expands over the entries of `src/features`, the source root of its
    `./dist/features/*/index.js` target: a window that adds the directory `b` there, or
    deletes each file of `a`, moves an alias, and one that adds a file to `a`, which the
    base holds, moves none."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    exports = {"./features/*": "./dist/features/*/index.js"}
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    _write(lib, "src/features/a/index.ts", "export const a = 1;\n")
    base = _commit(tmp_path, "base")
    _write(lib, "src/features/a/helper.ts", "export const h = 1;\n")
    _commit(tmp_path, "helper")
    helper = "packages/lib/src/features/a/helper.ts"
    assert _MOD.sources_moved(tmp_path, base, [helper], []) is False
    _write(lib, "src/features/b/index.ts", "export const b = 1;\n")
    added = [helper, "packages/lib/src/features/b/index.ts"]
    head = _commit(tmp_path, "b")
    assert _MOD.sources_moved(tmp_path, base, added, []) is True
    base = head
    (lib / "src/features/a/helper.ts").unlink()
    assert _MOD.sources_moved(tmp_path, base, [], [helper]) is False
    (lib / "src/features/a/index.ts").unlink()
    (lib / "src/features/a").rmdir()
    deleted = [helper, "packages/lib/src/features/a/index.ts"]
    assert _MOD.sources_moved(tmp_path, base, [], deleted) is True


def test_sources_moved_reads_a_pattern_export_of_a_missing_build_directory_in_the_package(
    tmp_path: Path,
) -> None:
    """`./*` exports `./dist/*.js` from a package with neither `dist` nor `src`, so the
    rewrite expands it over the package's own entries at either end of the window: one
    that adds a file elsewhere moves no alias, and one that adds `b.ts` to the package,
    or deletes `a.ts`, moves one, as the config check counts it."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {"./*": "./dist/*.js"}}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "a.ts", "export const a = 1;\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "docs/notes.md", "notes\n")
    head = _commit(tmp_path, "notes")
    assert _MOD.sources_moved(tmp_path, base, ["docs/notes.md"], []) is False
    _write(lib, "b.ts", "export const b = 1;\n")
    _commit(tmp_path, "b")
    added = "packages/lib/b.ts"
    assert _MOD.sources_moved(tmp_path, head, [added], []) is True
    assert _run("has-config", tmp_path, added, "--workspace-paths", "--base", head).returncode == 0
    (lib / "a.ts").unlink()
    assert _MOD.sources_moved(tmp_path, head, [], ["packages/lib/a.ts"]) is True


def test_sources_moved_reads_a_linked_source_as_the_file_it_leads_to(tmp_path: Path) -> None:
    """`src/index.ts` may be a link to `shared/index.ts`: a window that deletes only
    `shared/index.ts` leaves the link leading nowhere, so `./dist/index.js` takes
    `src/index/index.ts` in its place, though the window lists no file of the package."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
    _write(lib, "package.json", json.dumps(data))
    _write(tmp_path, "shared/index.ts", "export const b = 1;\n")
    _write(lib, "src/index/index.ts", "export const b = 2;\n")
    (lib / "src/index.ts").symlink_to("../../../shared/index.ts")
    base = _commit(tmp_path, "base")
    (tmp_path / "shared/index.ts").unlink()
    assert _MOD.sources_moved(tmp_path, base, [], ["shared/index.ts"]) is True


def test_sources_moved_counts_a_link_the_window_changes_in_place(tmp_path: Path) -> None:
    """`./dist/api.js` takes `src/api.ts` before `api.ts`, and `src` is a link to `v1`,
    which holds `api.ts`: retargeting the link to `v2`, which holds only `other.ts`, moves
    the export to `api.ts`, though git lists the link as changed, not added or deleted, and
    so does putting a directory that holds only `other.ts` in the link's place, which git
    lists as the link deleted and the file added. A link a read of the package's sources
    does not pass, as `docs/current`, moves none, nor does an edit of a file. The config
    check counts the first."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {".": "./dist/api.js"}}
    _write(lib, "package.json", json.dumps(data))
    for name in ("api.ts", "v1/api.ts", "v2/other.ts"):
        _write(lib, name, "export const b = 1;\n")
    for name in ("v1", "v2"):
        _write(tmp_path, f"docs/{name}/README.md", f"{name}\n")
    (lib / "src").symlink_to("v1")
    (tmp_path / "docs/current").symlink_to("v1")

    def relink(path: Path, target: str, message: str) -> str:
        path.unlink()
        path.symlink_to(target)
        return _commit(tmp_path, message)

    base = _commit(tmp_path, "base")
    head = relink(lib / "src", "v2", "retarget")
    assert _MOD.sources_moved(tmp_path, base, ["packages/lib/src"], []) is True
    rewrite = ("--workspace-paths", "--base", base)
    assert _run("has-config", tmp_path, "packages/lib/src", *rewrite).returncode == 0
    assert _MOD.sources_moved(tmp_path, base, ["packages/lib/src"], [], paths=False) is False
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    assert _MOD.sources_moved(tmp_path, base, ["packages/lib/src"], [], paths=False) is True
    (tmp_path / "node_modules/@x/lib").unlink()
    base, head = head, relink(lib / "src", "v1", "back")
    (lib / "src").unlink()
    _write(lib, "src/other.ts", "export const o = 1;\n")
    base, head = head, _commit(tmp_path, "a directory in the link's place")
    added, gone = ["packages/lib/src/other.ts"], ["packages/lib/src"]
    assert _MOD.sources_moved(tmp_path, base, added, gone) is True
    base, head = head, relink(tmp_path / "docs/current", "v2", "docs")
    assert _MOD.sources_moved(tmp_path, base, ["docs/current"], []) is False
    _write(lib, "v2/other.ts", "export const b = 2;\n")
    base, head = head, _commit(tmp_path, "edit")
    assert _MOD.sources_moved(tmp_path, base, ["packages/lib/v2/other.ts"], []) is False


def test_sources_moved_without_the_rewrite_counts_a_link_on_the_way_to_a_redirect(
    tmp_path: Path,
) -> None:
    """With the rewrite off, `app` reaches `@x/lib` through `node_modules/@x/lib`, whose
    `typesVersions` sends `src/index.js` below `alt`, a link to `v1`, which holds
    `src/index.ts`: retargeting the link to `v2`, which holds only `src/other.ts`, moves
    the import, though git lists the link as changed, not added or deleted, and the
    rewrite reads nothing below `alt`. Where no link leads `app` to the package, or the
    window retargets a link no resolution passes, it moves none."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    redirect = {"*": {"*": ["alt/*"]}}
    data = {"name": "@x/lib", "main": "./src/index.js", "typesVersions": redirect}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "src/index.js", "exports.b = 1;\n")
    _write(lib, "v1/src/index.ts", "export const b = 1;\n")
    _write(lib, "v2/src/other.ts", "export const o = 1;\n")
    (lib / "alt").symlink_to("v1")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/current").symlink_to("../packages/lib/v1")
    _write(tmp_path, ".gitignore", "node_modules/\n")  # installed, as a checkout's is
    base = _commit(tmp_path, "base")
    (lib / "alt").unlink()
    (lib / "alt").symlink_to("v2")
    head = _commit(tmp_path, "retarget")
    changed = ["packages/lib/alt"]
    assert _MOD.sources_moved(tmp_path, base, changed, [], paths=False) is False
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    assert _MOD.sources_moved(tmp_path, base, changed, [], paths=False) is True
    (tmp_path / "docs/current").unlink()
    (tmp_path / "docs/current").symlink_to("../packages/lib/v2")
    _commit(tmp_path, "retarget the docs")
    assert _MOD.sources_moved(tmp_path, head, ["docs/current"], [], paths=False) is False


def test_sources_moved_without_the_rewrite_counts_a_module_added_through_a_link_below_a_root(
    tmp_path: Path,
) -> None:
    """With the rewrite off, `app` reaches `@x/lib` through `node_modules/@x/lib`, whose
    `./*` export takes any module below `src`, and `src/shared` is a link to
    `vendor/shared`: adding `vendor/shared/x.ts` gives `@x/lib/shared/x` a file, which
    moves the import, though git lists a path outside the package. A module added beside
    the link's target moves none."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {"./*": "./src/*.ts"}}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "src/index.ts", "export const b = 1;\n")
    _write(tmp_path, "vendor/shared/a.ts", "export const a = 1;\n")
    (lib / "src/shared").symlink_to("../../../vendor/shared")
    _write(tmp_path, ".gitignore", "node_modules/\n")  # installed, as a checkout's is
    base = _commit(tmp_path, "base")
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, "vendor/shared/x.ts", "export const x = 1;\n")
    head = _commit(tmp_path, "through the link")
    added = ["vendor/shared/x.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], paths=False) is True
    _write(tmp_path, "vendor/other.ts", "export const o = 1;\n")
    _commit(tmp_path, "beside it")
    assert _MOD.sources_moved(tmp_path, head, ["vendor/other.ts"], [], paths=False) is False


def test_sources_moved_reads_a_pattern_export_through_a_linked_source_root(
    tmp_path: Path,
) -> None:
    """`packages/lib/src` may be a link to `shared-src`, so `./features/*` expands over the
    entries of `shared-src/features`, which the window names by their real paths: adding
    `shared-src/features/b/index.ts`, or deleting each file of `a`, moves an alias, and
    adding a file to `a`, which the base holds, moves none."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    exports = {"./features/*": "./dist/features/*/index.js"}
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    _write(tmp_path, "shared-src/features/a/index.ts", "export const a = 1;\n")
    (lib / "src").symlink_to("../../shared-src")
    base = _commit(tmp_path, "base")
    helper, b = "shared-src/features/a/helper.ts", "shared-src/features/b/index.ts"
    _write(tmp_path, helper, "export const h = 1;\n")
    _commit(tmp_path, "helper")
    assert _MOD.sources_moved(tmp_path, base, [helper], []) is False
    _write(tmp_path, b, "export const b = 1;\n")
    head = _commit(tmp_path, "b")
    assert _MOD.sources_moved(tmp_path, base, [helper, b], []) is True
    base = head
    (tmp_path / helper).unlink()
    assert _MOD.sources_moved(tmp_path, base, [], [helper]) is False
    (tmp_path / "shared-src/features/a/index.ts").unlink()
    (tmp_path / "shared-src/features/a").rmdir()
    deleted = [helper, "shared-src/features/a/index.ts"]
    assert _MOD.sources_moved(tmp_path, base, [], deleted) is True


@pytest.mark.parametrize(
    ("exports", "before", "after", "also", "spec"),
    [
        ({"./foo-*": "./dist/foo-*.js"}, "foo-a.ts", "bar.ts", [], "@x/lib/foo-a"),
        (
            {"./features/*": "./dist/features/*/index.js"},
            "features/a/index.ts",
            "features/.gitkeep",
            [],
            "@x/lib/features/a",
        ),
        (
            {"./features/*": "./dist/features/*.js"},
            "features/a.ts",
            "features/.gitkeep",
            ["dist/features/.gitkeep", "features/x.ts"],
            "@x/lib/features/a",
        ),
    ],
    ids=["prefix", "nested", "middle-form"],
)
def test_a_window_that_retargets_a_link_a_pattern_export_reads_through_moves_its_import(
    tmp_path: Path, exports: dict[str, str], before: str, after: str, also: list[str], spec: str
) -> None:
    """`@x/lib`'s config extends a file that does not exist, so its options are unknown,
    and `index.ts` imports the package by its own name through a pattern export. `src` is
    a link to `v1`, which holds the entry the import takes, and the window retargets it to
    `v2`, which holds none the `*` takes: the window moves the import, as a config that
    sets `outDir` takes `src/foo-a.ts` (or `src/features/a/index.ts`) at the base and
    nothing at the head. So it does where `src` is the middle form: `dist/features/`
    holds only a dot-file, and the rewrite expands over the package's own `features/`."""
    lib = tmp_path / "packages/lib"
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    _write(lib, "tsconfig.json", json.dumps({"extends": "./missing.json", "include": ["*.ts"]}))
    _write(lib, "index.ts", f'import {{ a }} from "{spec}";\nexport const x = a;\n')
    _write(lib, f"v1/{before}", "export const a = 1;\n")
    _write(lib, f"v2/{after}", "export const b = 1;\n")
    for rel in also:
        _write(lib, rel, "export const c = 1;\n")
    (lib / "src").symlink_to("v1")
    base = _commit(tmp_path, "base")
    (lib / "src").unlink()
    (lib / "src").symlink_to("v2")
    _commit(tmp_path, "retarget")
    moved = _MOD.sources_moved_for(tmp_path, base, ["packages/lib/src"], [])
    assert moved.by_name == frozenset({""})


@pytest.mark.parametrize(
    ("head", "window", "options"),
    [
        ("current/", "deletes", {"module": "nodenext", "moduleResolution": "nodenext"}),
        ("current/sub/", "deletes", {"module": "nodenext", "moduleResolution": "nodenext"}),
        ("current/", "deletes", None),
        ("current/", "leads-nowhere", {"module": "nodenext", "moduleResolution": "nodenext"}),
        ("current/sub/", "a-directory", {"module": "nodenext", "moduleResolution": "nodenext"}),
    ],
    ids=["deleted", "deleted-above-the-root", "unknown-options", "dangling", "a-directory"],
)
def test_a_window_that_removes_a_link_a_pattern_export_reads_through_moves_its_import(
    tmp_path: Path, head: str, window: str, options: dict[str, str] | None
) -> None:
    """`@x/lib` exports `./*` through `./current/*.js`, then `./fallback/*.js`, and
    `index.ts` imports `@x/lib/api` by the package's own name, under `nodenext` or under
    options that are unknown, as its config extends a file that does not exist. `current`
    is a link to `v1`, and both `v1` and `fallback` hold `api.ts`. A window that deletes
    the link, retargets it to nothing or puts a directory without `sub` in its place moves
    the import to `fallback/api.ts`, though neither end of it lists the link as a
    directory the pattern's root lies in: the member is selected and the config check
    counts the window. A window that deletes a link no resolution passes moves nothing."""
    lib = tmp_path / "packages/lib"
    exports = {"./*": [f"./{head}*.js", "./fallback/*.js"]}
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    config = {"compilerOptions": options} if options else {"extends": "./missing.json"}
    _write(lib, "tsconfig.json", json.dumps({**config, "include": ["index.ts"]}))
    _write(lib, "index.ts", 'import { a } from "@x/lib/api";\nexport const x = a;\n')
    for name in ("v1/api.ts", "v1/sub/api.ts", "fallback/api.ts"):
        _write(lib, name, "export const a = 1;\n")
    (lib / "current").symlink_to("v1")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/current").symlink_to("../packages/lib/v1")
    base = _commit(tmp_path, "base")
    (lib / "current").unlink()
    changed, deleted = [], ["packages/lib/current"]
    if window == "leads-nowhere":
        (lib / "current").symlink_to("gone")
        changed, deleted = deleted, []
    elif window == "a-directory":
        _write(lib, "current/other.ts", "export const o = 1;\n")
        changed = ["packages/lib/current/other.ts"]
    head_commit = _commit(tmp_path, window)
    moved = _MOD.sources_moved_for(tmp_path, base, changed, deleted, ["packages/lib"])
    assert moved.by_name == frozenset({"packages/lib"})
    window_args = []
    for flag, paths in (("--changed-file-list", changed), ("--deleted-file-list", deleted)):
        listed = tmp_path / ".git" / flag.strip("-")  # where no later commit takes it
        listed.write_bytes(b"".join(os.fsencode(path) + b"\0" for path in paths))
        window_args += [flag, str(listed)]
    for cmd, selected in (("filter", b"packages/lib\0"), ("has-config", b"")):
        out = subprocess.run(
            [sys.executable, str(_SCRIPT), cmd, "--checkout", str(tmp_path), "--base", base]
            + [*window_args, "packages/lib"],
            capture_output=True,
        )
        assert (out.returncode, out.stdout) == (0, selected), (cmd, out.stderr)
    (tmp_path / "docs/current").unlink()
    _commit(tmp_path, "docs")
    gone = ["docs/current"]
    assert _MOD.sources_moved_for(tmp_path, head_commit, [], gone, ["packages/lib"]).by_name == (
        frozenset()
    )


@pytest.mark.parametrize(
    ("rewrite", "extends"),
    [(False, None), (True, "@x/settings"), (True, None)],
    ids=["without-the-rewrite", "left-by-the-rewrite", "patched"],
)
def test_a_window_that_removes_a_link_a_pattern_export_reads_through_moves_a_linked_import(
    tmp_path: Path, rewrite: bool, extends: str | None
) -> None:
    """`app` reaches `@x/lib` through `packages/app/node_modules/@x/lib`, a link to the
    package, which exports `./*` through `./current/*.js`, then `./fallback/*.js`, and
    `src/index.ts` imports `@x/lib/api` under `nodenext`. `current` is a link to `v1`, and
    both `v1` and `fallback` hold `api.ts`. A window that deletes the link moves the import
    to `fallback/api.ts` (tsc 5.9.3), though neither end of it lists the link as a
    directory the pattern's root lies in: from a config the rewrite leaves as it is, as
    without the rewrite or where its `extends` entry names the config `@x/settings`'s
    `exports` sends it to, which the rewrite finds by no path, and from one it patches,
    with no alias of an export whose target is a list, which the compiler resolves
    through the link (`_through_link`). The config check counts the window. A window that
    deletes a link no resolution passes moves nothing."""
    settings = {"name": "@x/settings", "exports": {".": "./settings.json"}}
    _write(tmp_path, "node_modules/@x/settings/package.json", json.dumps(settings))
    options = {"module": "nodenext", "moduleResolution": "nodenext"}
    settings_config = json.dumps({"compilerOptions": options})
    _write(tmp_path, "node_modules/@x/settings/settings.json", settings_config)
    _write(tmp_path, ".gitignore", "node_modules/\n")
    lib = tmp_path / "packages/lib"
    exports = {"./*": ["./current/*.js", "./fallback/*.js"]}
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    for name in ("v1/api.ts", "fallback/api.ts"):
        _write(lib, name, "export const a = 1;\n")
    (lib / "current").symlink_to("v1")
    app = tmp_path / "packages/app"
    _write(app, "package.json", json.dumps({"name": "@x/app"}))
    config = {"extends": extends} if extends else {"compilerOptions": options}
    _write(app, "tsconfig.json", json.dumps({**config, "include": ["src"]}))
    _write(app, "src/index.ts", 'import { a } from "@x/lib/api";\nexport const x = a;\n')
    (app / "node_modules/@x").mkdir(parents=True)
    (app / "node_modules/@x/lib").symlink_to("../../../lib")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/current").symlink_to("../packages/lib/v1")
    base = _commit(tmp_path, "base")
    (lib / "current").unlink()
    head = _commit(tmp_path, "deletes")
    deleted = ["packages/lib/current"]
    moved = _MOD.sources_moved_for(tmp_path, base, [], deleted, ["packages/app"], paths=rewrite)
    assert moved == (True, frozenset())
    listed = tmp_path / ".git" / "deleted-file-list"  # where no later commit takes it
    listed.write_bytes(os.fsencode(deleted[0]) + b"\0")
    window = ["--base", base, "--deleted-file-list", str(listed)]
    paths = ["--workspace-paths"] if rewrite else []
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + [*window, *paths, "packages/app"],
        capture_output=True,
    )
    assert out.returncode == 0, out.stderr
    (tmp_path / "docs/current").unlink()
    _commit(tmp_path, "docs")
    gone = ["docs/current"]
    elsewhere = _MOD.sources_moved_for(tmp_path, head, [], gone, ["packages/app"], paths=rewrite)
    assert elsewhere == (False, frozenset())


def test_sources_moved_reads_only_the_packages_another_config_takes_aliases_of(
    tmp_path: Path,
) -> None:
    """The rewrite gives a config the aliases of each package but the innermost one holding
    it, so a single package's `./*` export is written into no config: adding `src/new.ts`
    moves no alias, and the config check does not count it. A member outside the package,
    which no package holds, takes its aliases."""
    exports = {"./*": "./dist/*.js"}
    _write(tmp_path, "package.json", json.dumps({"name": "solo", "exports": exports}))
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "src/a.ts", "export const a = 1;\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "src/new.ts", "export const n = 1;\n")
    _commit(tmp_path, "new")
    added = ["src/new.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, []) is False
    rewrite = ("--workspace-paths", "--base", base)
    assert _run("has-config", tmp_path, added[0], *rewrite).returncode == 1
    lib = tmp_path / "packages/lib"
    _write(lib, "package.json", json.dumps({"name": "@x/lib", "exports": exports}))
    _write(lib, "src/a.ts", "export const a = 1;\n")
    base = _commit(tmp_path, "lib")
    _write(lib, "src/new.ts", "export const n = 1;\n")
    _commit(tmp_path, "lib new")
    added = ["packages/lib/src/new.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], ["packages/lib"]) is False
    assert _MOD.sources_moved(tmp_path, base, added, [], ["tools", "packages/lib"]) is True


@pytest.mark.parametrize("own_config", [False, True])
def test_sources_moved_reads_the_owner_a_stub_package_gives_a_member(
    tmp_path: Path, own_config: bool
) -> None:
    """The harness indexes a member directory that holds neither a `tsconfig.json` nor a
    `package.json` through a generated config beside a stub `package.json`
    (`index_workspace`), which makes the member the owner of that config: so
    `packages/lib/examples`, inside `@x/lib`, takes the aliases of `@x/lib`, and moving
    `src/index.ts` to `src/index/index.ts` moves one. With a `tsconfig.json` of its own
    there, `@x/lib` holds that config and gives it none."""
    lib = tmp_path / "packages/lib"
    data = {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "tsconfig.json", json.dumps({"include": ["src"]}))
    _write(lib, "src/index.ts", "export const b = 1;\n")
    _write(lib, "examples/main.ts", 'import { b } from "@x/lib";\nexport const m = b;\n')
    if own_config:
        _write(lib, "examples/tsconfig.json", json.dumps({"include": ["."]}))
    base = _commit(tmp_path, "base")
    (lib / "src/index").mkdir()
    (lib / "src/index.ts").rename(lib / "src/index/index.ts")
    _commit(tmp_path, "move")
    moved = ["packages/lib/src/index/index.ts"], ["packages/lib/src/index.ts"]
    members = ["packages/lib", "packages/lib/examples"]
    assert _MOD.sources_moved(tmp_path, base, *moved, members) is not own_config


def test_filter_and_config_check_fail_when_the_base_tree_cannot_be_read(
    tmp_path: Path,
) -> None:
    """`sources_moved` reads the window's diff to tell an added file from an edited one:
    where git cannot read the base, the filter and the config check exit 2, as a check
    that answered no would let the pass convert only the files it changed."""
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/src/a.ts", "export const a = 1;\n")
    _commit(tmp_path, "base")
    rewrite = ("--workspace-paths", "--base", "0" * 40)
    changed = "packages/lib/src/a.ts"
    for cmd, *members in (("filter", "--", "packages/lib"), ("has-config",)):
        out = _run(cmd, tmp_path, changed, *rewrite, *members)
        assert out.returncode == 2, (cmd, out.stderr)
        assert b"diff" in out.stderr, (cmd, out.stderr)


def test_sources_moved_reads_the_window_and_not_the_whole_base_tree(tmp_path: Path) -> None:
    """The added paths come from the window's diff, which costs what the window holds: with
    a git that refuses to list a tree whole, the config check still counts a window that
    moves `src/index.ts` to `src/index/index.ts`, and the filter keeps every member."""
    lib = tmp_path / "packages/lib"
    _consumer(tmp_path)
    data = {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
    _write(lib, "package.json", json.dumps(data))
    _write(lib, "src/index.ts", "export const b = 1;\n")
    base = _commit(tmp_path, "base")
    (lib / "src/index").mkdir()
    (lib / "src/index.ts").rename(lib / "src/index/index.ts")
    _commit(tmp_path, "move")
    real_git = shutil.which("git")
    assert real_git
    stub = tmp_path / "bin/git"
    stub.parent.mkdir()
    stub.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" ls-tree "*"-r "*) echo "ls-tree -r refused" >&2; exit 1 ;; esac\n'
        f'exec "{real_git}" "$@"\n'
    )
    stub.chmod(0o755)
    (tmp_path / "changed.txt").write_bytes(b"packages/lib/src/index/index.ts\0")
    (tmp_path / "deleted.txt").write_bytes(b"packages/lib/src/index.ts\0")
    env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}"}
    members = ["packages/app", "packages/lib"]
    for cmd in ("has-config", "filter"):
        out = subprocess.run(
            [sys.executable, str(_SCRIPT), cmd, "--checkout", str(tmp_path)]
            + ["--changed-file-list", str(tmp_path / "changed.txt")]
            + ["--deleted-file-list", str(tmp_path / "deleted.txt")]
            + ["--workspace-paths", "--base", base, "--", *members],
            capture_output=True,
            env=env,
        )
        assert out.returncode == 0, (cmd, out.stderr)
        if cmd == "filter":
            assert [p for p in out.stdout.decode().split("\0") if p] == members


def _collapsed(root: Path, member_config: str, base: str, head: str, *others: str) -> str:
    """A root that names `member_config` and `others`, whose config holds `base` in the
    first commit and `head` in the second, which is checked out; the first commit."""
    member = member_config.removesuffix("/tsconfig.json")
    _write(root, "tsconfig.json", _umbrella(member, *others))
    for other in ("a", "b", *others):
        _write(root, f"{other}/tsconfig.json", _LEAF)
    _write(root, member_config, base)
    first = _commit(root, "base")
    _write(root, member_config, head)
    _commit(root, "head")
    return first


def test_a_collapsed_hub_selects_every_member_by_its_base_config(tmp_path: Path) -> None:
    """A root may reference a hub directly: when the hub collapses into a
    leaf, its own config becomes a member's stop config, and the head tree
    cannot tell it from a leaf that always was one. From the window's base, the
    filter reads it was an umbrella there (`hubs_at`): the change retired the members
    it expanded, and it keeps the full set. A stop config that was a leaf at BASE
    adds and removes no member: it selects only its member."""
    hub, leaf = _umbrella("../a", "../b"), json.dumps({"include": ["src", "more"]})
    root = tmp_path / "collapsed"
    base = _collapsed(root, "hub/tsconfig.json", hub, _LEAF, "other")
    projects = discover_umbrella_projects(root)
    assert projects == ["hub", "other"]
    # without the base the head tree reads a leaf
    assert _selected(root, projects, "hub/tsconfig.json") == ["hub"]
    assert _selected(root, projects, "hub/tsconfig.json", base=base) == projects
    # a leaf at BASE was a member there too: its change retires no member
    root = tmp_path / "leaf"
    base = _collapsed(root, "hub/tsconfig.json", _LEAF, leaf, "other")
    assert _selected(root, projects, "hub/tsconfig.json", base=base) == ["hub"]
    # the same collapse through an explicit-file member
    root = tmp_path / "explicit"
    base = _collapsed(root, "app/tsconfig.build.json", _umbrella("../a"), _LEAF, "libs/core")
    projects = discover_umbrella_projects(root)
    assert projects == ["app/tsconfig.build.json", "libs/core"]
    assert _selected(root, projects, "app/tsconfig.build.json", base=base) == projects
    # a nested hub's collapse reads the same way
    root = tmp_path / "nested"
    base = _collapsed(root, "app/hub/tsconfig.json", _umbrella("../../a"), _LEAF, "app", "other")
    projects = discover_umbrella_projects(root)
    assert projects == ["app/hub", "app", "other"]
    assert _selected(root, projects, "app/hub/tsconfig.json", base=base) == projects


def test_an_explicit_member_named_by_a_non_tsconfig_json_selects_itself(tmp_path: Path) -> None:
    """Discovery accepts any explicit `.json` reference, so `app/build.json`
    is a member. Changing that member's own config is its own change: it
    selects that member even though the resolution-change name guard only
    knows tsconfig and jsconfig names, and the configs the members read leave a
    member's own out (`extended_configs`)."""
    root = tmp_path / "build"
    _write(root, "tsconfig.json", _umbrella("app/build.json", "libs/core"))
    _write(root, "app/build.json", _LEAF)
    _write(root, "libs/core/tsconfig.json", _LEAF)
    _commit(root, "init")
    assert _selected(root, ["app/build.json", "libs/core"], "app/build.json") == ["app/build.json"]
    # a jsconfig member's own config is its own change too
    root = tmp_path / "jsconfig"
    _write(root, "tsconfig.json", _umbrella("web/jsconfig.json", "lib"))
    _write(root, "web/jsconfig.json", _LEAF)
    _write(root, "lib/tsconfig.json", _LEAF)
    _commit(root, "init")
    projects = ["web/jsconfig.json", "lib"]
    assert _selected(root, projects, "web/jsconfig.json") == ["web/jsconfig.json"]
    # and its collapse is the same collapse: an umbrella at BASE keeps the
    # full set whatever the member's config is named
    for config, others in (("app/build.json", ("libs/core",)), ("build.json", ("other",))):
        root = tmp_path / f"collapsed-{config.replace('/', '-')}"
        hub = _umbrella("a") if "/" not in config else _umbrella("../a")
        base = _collapsed(root, config, hub, _LEAF, *others)
        projects = [config, *others]
        assert discover_umbrella_projects(root) == projects
        assert _selected(root, projects, config, base=base) == projects
        # a leaf at BASE retires no member
        root = tmp_path / f"leaf-{config.replace('/', '-')}"
        base = _collapsed(root, config, _LEAF, json.dumps({"include": ["more"]}), *others)
        assert _selected(root, projects, config, base=base) == [config]
    # a root tsconfig is shared already
    assert _selected(root, projects, "tsconfig.json") == projects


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
    """`hubs_at` rejects a non-object JSON at BASE the way `load_tsconfig` does: a
    fixture like `[1, 2]` is no config, under a tsconfig's name or a member's own
    config's too, and handing it to `is_umbrella_tsconfig` would raise instead of
    selecting."""
    _write(tmp_path, "fixtures/rows.json", "[1, 2]\n")
    _write(tmp_path, "fixtures/tsconfig.json", "[1, 2]\n")
    _write(tmp_path, "app/build.json", "[1, 2]\n")
    _write(tmp_path, "tsconfig.json", json.dumps({"include": ["*.ts"]}))
    base = _commit(tmp_path, "init")
    paths = ["fixtures/rows.json", "fixtures/tsconfig.json", "app/build.json"]
    paths += ["tsconfig.json", "missing.json"]
    assert _MOD.hubs_at(tmp_path, base, paths, ["app/build.json"]) == set()


def test_an_expanded_hub_config_change_selects_every_member(tmp_path: Path) -> None:
    """The root references `app`, `app/hub/build.json` and `other`; the hub
    config is an umbrella (`files: []`, references `../../b`). Discovery
    names `[app, b, other]`: the hub itself is absent from the member list and
    its name is no tsconfig, so neither the stop-config rule nor the name guard
    sees its change. As an umbrella config the member list is read from
    (`umbrella_configs`), the change keeps the full set, and `has-config`, which
    reads the configs the root references, sees it."""
    _write(tmp_path, "tsconfig.json", _umbrella("app", "app/hub/build.json", "other"))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for member in ("a", "b"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "app/hub/build.json", _umbrella("../../b"))
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["app", "b", "other"]
    hubs = _MOD.umbrella_configs(tmp_path)
    assert hubs == {"tsconfig.json", "app/hub/build.json"}
    change = ["app/hub/build.json"]
    # without the hubs the change selects nothing and gates nothing
    assert select_projects_for_delta(projects, change) == []
    assert select_projects_for_delta(projects, change, hubs=hubs) == projects
    _commit(tmp_path, "init")
    assert _selected(tmp_path, projects, change[0]) == projects
    # and has-config sees it: the config-only window must convert what it
    # reindexed, with the checkout to read the configs from
    changed = tmp_path / "changed.txt"
    changed.write_bytes(os.fsencode(change[0]) + b"\0")
    for extra in ([], ["--checkout", str(tmp_path)]):
        rc = subprocess.run(
            [sys.executable, str(_SCRIPT), "has-config", "--changed-file-list", str(changed)]
            + [*extra, "--", *projects],
            capture_output=True,
        ).returncode
        assert rc == (1 if not extra else 0)


def test_a_deleted_explicit_member_reads_its_base_config_too(tmp_path: Path) -> None:
    """Deleting an explicit member's config is that member's own change:
    HEAD discovery still names the member (the reference resolves to nothing,
    and a missing target is still a member), so the filter selects it alone,
    unless it was an umbrella at BASE, whose deletion retired the members it
    expanded: only the full set retires their rows."""
    projects = ["app/build.json", "other", "libs/core"]
    for name, base_config, selected in (
        ("leaf", _LEAF, ["app/build.json"]),
        ("hub", _umbrella("../a"), projects),
    ):
        root = tmp_path / name
        _write(root, "tsconfig.json", _umbrella(*projects))
        for member in ("a", "other", "libs/core"):
            _write(root, f"{member}/tsconfig.json", _LEAF)
        _write(root, "app/build.json", base_config)
        base = _commit(root, "base")
        (root / "app/build.json").unlink()
        _commit(root, "head")
        assert discover_umbrella_projects(root) == projects
        assert _selected(root, projects, "app/build.json", base=base, deleted=True) == selected


def test_a_hub_that_collapsed_to_a_member_change_selects_every_member(tmp_path: Path) -> None:
    """A hub inside a member that collapsed into a leaf since the last pass
    retired the members it used to expand (discovery walked `[app, a, other]`,
    now names `[app, app/hub, other]`). Its config is now a member's stop
    config below the member `app`; the head tree alone selects the members that
    own it, and from the window's base the filter reads it was an umbrella there,
    so only the full set retires `a`'s rows."""
    _write(tmp_path, "tsconfig.json", _umbrella("app", "app/hub", "other"))
    for member in ("app", "other", "a"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "app/hub/tsconfig.json", _umbrella("../../a"))
    assert discover_umbrella_projects(tmp_path) == ["app", "a", "other"]
    base = _commit(tmp_path, "base")
    _write(tmp_path, "app/hub/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _commit(tmp_path, "head")
    projects = discover_umbrella_projects(tmp_path)
    assert projects == ["app", "app/hub", "other"]
    assert _selected(tmp_path, projects, "app/hub/tsconfig.json") == ["app", "app/hub"]
    assert _selected(tmp_path, projects, "app/hub/tsconfig.json", base=base) == projects


def test_a_hub_inside_a_member_change_selects_every_member(tmp_path: Path) -> None:
    """A root may reference a member and a hub inside it: `app/hub` holds an
    umbrella whose references name members outside `app`. Changing the hub's
    reference swaps a member (discovery walks `[app, a, other]`, then
    `[app, b, other]`), yet the hub sits below the member `app`, so a rule
    keyed on member scopes owns it for `app` alone and the swap is missed. The
    hub is an umbrella config the member list is read from, so the selector
    keeps the full set: the rebuild covers the member that entered and the full
    pass retires the one that left."""
    _write(tmp_path, "tsconfig.json", _umbrella("app", "app/hub", "other"))
    _write(tmp_path, "app/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for member in ("a", "b"):
        _write(tmp_path, f"{member}/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    for hub in ("../../a", "../../b"):
        _write(tmp_path, "app/hub/tsconfig.json", _umbrella(hub))
        _commit(tmp_path, hub)
        projects = discover_umbrella_projects(tmp_path)
        # the window changed only the hub; an [app] selection would leave the
        # departing member live and miss the entering one
        assert _selected(tmp_path, projects, "app/hub/tsconfig.json") == projects
    assert discover_umbrella_projects(tmp_path) == ["app", "b", "other"]


def test_filter_reads_base_only_for_config_names(tmp_path: Path) -> None:
    """The filter reads BASE only for config names. An explicit member's own
    config named something other than tsconfig* (`app/build.json`) still reads
    BASE, so its collapse from an umbrella keeps the full set; a non-member JSON
    fixture is not loaded as a config even when its object has an umbrella's
    shape, or is past the read limit (either would otherwise force a full
    rebuild)."""
    _write(tmp_path, "tsconfig.json", _umbrella("app/build.json", "other"))
    _write(tmp_path, "app/build.json", _umbrella("../extra"))
    _write(tmp_path, "extra/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "other/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _write(tmp_path, "fixtures/rows.json", _umbrella("../app"))
    _write(tmp_path, "fixtures/large.json", json.dumps({"rows": "x" * 2**20}))
    base = _commit(tmp_path, "base")
    _write(tmp_path, "app/build.json", json.dumps({"include": ["src"]}))
    _write(tmp_path, "fixtures/rows.json", json.dumps({"a": 2}))
    _write(tmp_path, "fixtures/large.json", json.dumps({"rows": "y" * 2**20}))
    _commit(tmp_path, "head")
    projects = ["app/build.json", "other"]
    assert discover_umbrella_projects(tmp_path) == projects
    # the fixtures look like an umbrella, or are too large to read, but are no config
    assert _selected(tmp_path, projects, "fixtures/rows.json", base=base) == []
    assert _selected(tmp_path, projects, "fixtures/large.json", base=base) == []
    # an explicit member config keeps its BASE content whatever it is named
    assert _selected(tmp_path, projects, "app/build.json", base=base) == projects


@pytest.mark.parametrize("extends", ["./base.json", "./missing.json"], ids=["read", "unread"])
def test_sources_moved_takes_any_module_of_a_package_a_config_of_unknown_suffixes_links(
    tmp_path: Path, extends: str
) -> None:
    """Without the rewrite, `app` reaches `@x/lib` through the workspace's link in
    node_modules. A config whose `moduleSuffixes` the check reads tries only the files its
    suffixes name, so an added `src/helper.ts` moves no import of the package; one whose
    `extends` chain it cannot follow can take any module of the package, and the added
    file moves the import."""
    lib = {"name": "@x/lib", "exports": {".": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    _write(tmp_path, "packages/lib/src/index.ts", "export const b = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, "packages/app/base.json", json.dumps({"compilerOptions": {}}))
    app = {"extends": extends, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(app))
    _write(tmp_path, ".gitignore", "node_modules/\n")
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/helper.ts", "export const h = 1;\n")
    _commit(tmp_path, "helper")
    added = ["packages/lib/src/helper.ts"]
    moved = _MOD.sources_moved(tmp_path, base, added, [], ["packages/app"], paths=False)
    assert moved is (extends == "./missing.json")


def test_a_module_suffix_goes_between_a_name_and_the_extension_the_compiler_reads_off_it() -> None:
    """The compiler puts a module suffix before the extension it reads off a name
    (`tryGetExtensionFromPath`): a declaration's whole `.d.ts`, `.json`, and none for a
    name with no extension it knows. It joins the suffix to the name as it is, so a
    suffix `/native` names a file in a directory of that name, and a name that is all
    extension, `pkg/.ts`, takes it in its own directory."""
    names = [Path("src/index.d.ts"), Path("data.json"), Path("lib/index.mjs"), Path("src/a.b")]
    got = _MOD._suffixed([*names, Path("pkg/.ts")], {".native", "/native"})
    assert got == [
        Path("src/index.native.d.ts"),
        Path("src/index/native.d.ts"),
        Path("data.native.json"),
        Path("data/native.json"),
        Path("lib/index.native.mjs"),
        Path("lib/index/native.mjs"),
        Path("src/a.b.native"),
        Path("src/a.b/native"),
        Path("pkg/.native.ts"),
        Path("pkg/native.ts"),
    ]


def _suffixed_workspace(
    root: Path, lib: dict[str, Any], app: dict[str, dict[str, Any]], linked_in: str = "."
) -> None:
    """`@x/lib`, whose manifest holds `lib`, with `src/import.ts`, `src/index.ts` and a link
    `src/a.ts`, and `@x/app`, whose configs `app` names, linked to it through the
    `node_modules/@x/lib` of the directory `linked_in`, the workspace's by default."""
    _write(root, "packages/lib/package.json", json.dumps({"name": "@x/lib", **lib}))
    for name in ("import.ts", "index.ts", "a.ts"):
        _write(root, f"packages/lib/src/{name}", "export const b = 1;\n")
    _write(root, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    for name, config in app.items():
        _write(root, f"packages/app/{name}", json.dumps(config))
    _write(root, ".gitignore", "node_modules/\n")
    (root / linked_in / "node_modules/@x").mkdir(parents=True, exist_ok=True)
    lib_dir = os.path.relpath(root / "packages/lib", root / linked_in / "node_modules/@x")
    (root / linked_in / "node_modules/@x/lib").symlink_to(lib_dir)


_NATIVE = {"moduleResolution": "Node16", "module": "Node16", "moduleSuffixes": [".native", ""]}


@pytest.mark.parametrize("case", ["referenced-unread", "referenced-condition", "relinked"])
def test_sources_moved_under_the_rewrite_tries_the_suffixes_of_the_projects_it_leaves(
    tmp_path: Path, case: str
) -> None:
    """Under the rewrite, `app`'s `tsconfig.json` references `tsconfig.app.json`, which the
    rewrite does not patch, so that project resolves `@x/lib` itself, through the link:
    adding `src/index.native.ts` moves its import where its `extends` reaches suffixes the
    check cannot read, and where it sets `.native` and takes the `require` export
    `./src/index.js` while the rewrite's alias names the `import` one. A window that
    retargets the link `src/index.native.ts`, which the patched config tries before the
    alias `src/index.ts`, moves the import too."""
    referencing = {"files": [], "references": [{"path": "./tsconfig.app.json"}]}
    conditions = {".": {"import": "./src/import.js", "require": "./src/index.js"}}
    if case == "relinked":
        app = {"tsconfig.json": {"compilerOptions": _NATIVE, "include": ["src"]}}
        _suffixed_workspace(tmp_path, {"exports": {".": "./src/index.js"}}, app)
        (tmp_path / "packages/lib/src/index.native.ts").symlink_to("a.ts")
    else:
        own = {"extends": "@x/config/native"} if case == "referenced-unread" else {}
        project = {**own, "compilerOptions": {} if own else _NATIVE, "include": ["src"]}
        app = {"tsconfig.json": referencing, "tsconfig.app.json": project}
        _suffixed_workspace(tmp_path, {"exports": conditions}, app)
    base = _commit(tmp_path, "base")
    changed = ["packages/lib/src/index.native.ts"]
    if case == "relinked":
        (tmp_path / "packages/lib/src/index.native.ts").unlink()
        (tmp_path / "packages/lib/src/index.native.ts").symlink_to("gone.ts")
    else:
        _write(tmp_path, changed[0], "export const b = 2;\n")
    _commit(tmp_path, "head")
    assert _MOD.sources_moved(tmp_path, base, changed, [], [], paths=True) is True


_CONDITIONS = {".": {"import": "./src/import.js", "require": "./src/index.js"}}


@pytest.mark.parametrize(
    ("exports", "added", "moved"),
    [
        ({".": "./src/index.js"}, "src/index.d.ts", False),
        (_CONDITIONS, "src/index.d.ts", False),
        ({".": "./src/index.js", "./extra": "./src/extra.js"}, "src/extra.d.ts", True),
        ({"./*": "./src/*.js"}, "src/deep/nested.ts", True),
        ({"./*": "./dist/*.js"}, "src/deep/nested.ts", False),
    ],
    ids=["aliased", "aliased-condition", "unaliased", "nested-pattern", "build-pattern"],
)
def test_sources_moved_under_the_rewrite_reads_through_a_link_only_the_entries_it_leaves(
    tmp_path: Path, exports: dict[str, Any], added: str, moved: bool
) -> None:
    """`app`, patched by the rewrite, reaches `@x/lib` through the workspace's link too.
    The alias of an entry resolves first, so a declaration added beside `src/index.ts`,
    which it names, or for the `require` export where it names the `import` one, moves
    nothing. The rewrite writes no alias for `./extra`, which has no source, nor for a
    subpath below an entry of a pattern, and the compiler resolves those through the
    link: `src/extra.d.ts` and `src/deep/nested.ts` move them. Through the link it reads
    a target as written, so `src/deep/nested.ts` is no entry of an unbuilt `./dist/*`."""
    node = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    app = {"tsconfig.json": {"compilerOptions": node, "include": ["src"]}}
    _suffixed_workspace(tmp_path, {"exports": exports}, app)
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"packages/lib/{added}", "export declare const b: number;\n")
    _commit(tmp_path, "head")
    changed = [f"packages/lib/{added}"]
    assert _MOD.sources_moved(tmp_path, base, changed, [], [], paths=True) is moved


_GENERATED = {"paths": {"@x/*": ["./generated/*"]}}


@pytest.mark.parametrize(
    ("configs", "held", "moved"),
    [
        ({"tsconfig.json": {"compilerOptions": {**_NATIVE, **_GENERATED}}}, False, True),
        (
            {
                "base.json": {"compilerOptions": _GENERATED},
                "tsconfig.json": {"extends": "./base.json", "compilerOptions": _NATIVE},
            },
            False,
            True,
        ),
        (
            {"tsconfig.json": {"compilerOptions": {**_NATIVE, "moduleSuffixes": [".native"]}}},
            False,
            True,
        ),
        (
            {"tsconfig.json": {"compilerOptions": {**_NATIVE, "moduleSuffixes": [".native"]}}},
            True,
            False,
        ),
    ],
    ids=["project-alias", "inherited-alias", "no-empty-suffix", "suffixed-alias"],
)
def test_sources_moved_under_the_rewrite_reads_through_a_link_an_alias_that_finds_no_file(
    tmp_path: Path, configs: dict[str, dict[str, Any]], held: bool, moved: bool
) -> None:
    """`app`, patched by the rewrite, reaches `@x/lib` through the workspace's link too,
    and the compiler goes on to that link where the alias in effect finds no file. The
    rewrite writes no alias where one `app` sets, or its `extends` chain gives it, matches
    the specifier, such as `@x/*`, whatever it resolves to; and the alias `src/import.ts`
    it writes, after the `import` export, is tried only under `.native` where `app`'s
    suffixes hold no empty entry, and finds no file. Either way adding
    `src/index.native.ts`, which the `require` export `./src/index.js` takes through the
    link, moves the import; not where `src/import.native.ts` is there at both ends, which
    the alias takes."""
    app = {**configs, "tsconfig.json": {**configs["tsconfig.json"], "include": ["src"]}}
    _suffixed_workspace(tmp_path, {"exports": _CONDITIONS}, app)
    if held:
        _write(tmp_path, "packages/lib/src/import.native.ts", "export const b = 1;\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const b = 2;\n")
    _commit(tmp_path, "head")
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], [], paths=True) is moved


@pytest.mark.parametrize(
    ("added", "moved"),
    [
        ("src/index.native.tsx", True),
        ("src/index.native.d.ts", True),
        ("src/index.ts.native.ts", True),
        ("src/index.web.tsx", False),
    ],
    ids=["tsx", "declaration", "whole-name", "other-suffix"],
)
def test_sources_moved_under_the_rewrite_compares_each_extension_an_alias_with_no_bare_suffix_takes(
    tmp_path: Path, added: str, moved: bool
) -> None:
    """`app`'s `moduleSuffixes` hold no empty entry, so the compiler tries the alias
    `src/index.ts` the rewrite writes for `./dist/index.js` as `src/index.native.ts`, and
    where that is no file, `src/index.native` with each extension it tries, `.tsx` and
    `.d.ts` among them, and, as `app` is CommonJS, `src/index.ts.native` with each, before
    the link, which reads the export as written, `dist/`. Adding `src/index.native.tsx`,
    `src/index.native.d.ts` or `src/index.ts.native.ts` moves the import; a file of a
    suffix `app` does not set moves nothing."""
    options = {**_NATIVE, "moduleSuffixes": [".native"]}
    app = {"tsconfig.json": {"compilerOptions": options, "include": ["src"]}}
    _suffixed_workspace(tmp_path, {"exports": {".": "./dist/index.js"}}, app)
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"packages/lib/{added}", "export declare const b: number;\n")
    _commit(tmp_path, "head")
    changed = [f"packages/lib/{added}"]
    assert _MOD.sources_moved(tmp_path, base, changed, [], [], paths=True) is moved


@pytest.mark.parametrize("change", ["retarget", "into-link"])
def test_sources_moved_under_the_rewrite_reads_a_link_at_each_extension_of_an_alias(
    tmp_path: Path, change: str
) -> None:
    """Under `[".native"]` alone the compiler takes `src/index.native.tsx` for the alias
    `src/index.ts` of `./dist/index.js` (`tryAddingExtensions`), so a window that
    retargets a link at that name to a file that is not there, or turns the file there
    into a link, moves the import."""
    options = {**_NATIVE, "moduleSuffixes": [".native"]}
    app = {"tsconfig.json": {"compilerOptions": options, "include": ["src"]}}
    _suffixed_workspace(tmp_path, {"exports": {".": "./dist/index.js"}}, app)
    native = tmp_path / "packages/lib/src/index.native.tsx"
    if change == "retarget":
        native.symlink_to("a.ts")
    else:
        native.write_text("export const b = 1;\n")
    base = _commit(tmp_path, "base")
    native.unlink()
    native.symlink_to("gone.ts" if change == "retarget" else "a.ts")
    _commit(tmp_path, "head")
    changed = ["packages/lib/src/index.native.tsx"]
    assert _MOD.sources_moved(tmp_path, base, changed, [], [], paths=True) is True


def test_a_window_s_base_names_each_path_as_the_walk_through_its_links_does(
    tmp_path: Path,
) -> None:
    """`_FilesAtBase` names a path below directories the walk from the root passes no link
    to, itself none, without the walk: by its own name, and by the first directory on the
    way the tree lacks. Each name is the one `_reported_names` gives, for a file, a missing
    file or directory, and a path through a directory link, a file link, a dangling link,
    a file on the way, `..`, a name outside the tree, and below more missing directories
    than the interpreter recurses."""
    root = tmp_path.resolve()
    _write(root, "pkg/src/index.ts", "")
    (root / "pkg/linked").symlink_to("src")
    (root / "pkg/src/alias.ts").symlink_to("index.ts")
    (root / "pkg/src/gone.ts").symlink_to("missing.ts")
    at_base = _MOD._FilesAtBase(root, frozenset(), frozenset())
    for rel in (
        "pkg/src/index.ts",
        "pkg/src/index.d.ts",
        "pkg/dist/index.js",
        "pkg/dist/deep/index.js",
        "pkg/linked/index.ts",
        "pkg/linked/missing/index.ts",
        "pkg/src/alias.ts",
        "pkg/src/gone.ts",
        "pkg/src/index.ts/index.ts",
        "pkg/linked/../src/index.ts",
        "../elsewhere/index.ts",
        "pkg/" + "a/" * 1200 + "index.ts",  # deeper than the interpreter's recursion
    ):
        path = root / rel
        assert at_base._names(path) == _MOD._reported_names(path, root, root), rel


@pytest.mark.parametrize("bare_first", [False, True], ids=["bare-linked", "bare-unlinked"])
def test_sources_moved_reads_each_config_by_its_own_suffixes_where_their_aliases_match(
    tmp_path: Path, bare_first: bool
) -> None:
    """`app` and a second config set no alias, and the rewrite writes each the alias
    `src/import.ts` of `@x/lib`'s `import` export. Under `app`'s `[".native", ""]` the
    alias resolves; under the other's `[".native"]` it finds no file, so that config takes
    the `require` export `./src/index.js` through a link, where one leads it there. `web`,
    linked through the workspace's `node_modules`, moves its import when
    `src/index.native.ts` is added. `aaa`, read before `app` and linked to nothing, moves
    none, and `app`, linked from its own `node_modules`, takes its alias: the window moves
    nothing, whichever config is read first."""
    app = {"tsconfig.json": {"compilerOptions": _NATIVE, "include": ["src"]}}
    linked_in = "packages/app" if bare_first else "."
    _suffixed_workspace(tmp_path, {"exports": _CONDITIONS}, app, linked_in)
    other = "packages/aaa" if bare_first else "packages/web"
    native = {**_NATIVE, "moduleSuffixes": [".native"]}
    _write(tmp_path, f"{other}/package.json", json.dumps({"name": f"@x/{other[9:]}"}))
    _write(tmp_path, f"{other}/tsconfig.json", json.dumps({"compilerOptions": native}))
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const b = 2;\n")
    _commit(tmp_path, "head")
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], [], paths=True) is not bare_first


@pytest.mark.parametrize("aliased", [False, True], ids=["unlinked-alias", "linked-alias"])
def test_sources_moved_under_the_rewrite_reads_a_link_only_for_a_config_it_leads_from(
    tmp_path: Path, aliased: bool
) -> None:
    """`app` sets `@x/*` to `./generated/*`, which finds no file, but no link leads it to
    `@x/lib`; `web` is linked to the package from its own `node_modules` and takes the
    alias `src/import.ts` the rewrite writes, which resolves. Adding `src/index.native.ts`
    moves neither import; it moves `web`'s where `web` sets that alias too."""
    native = {"compilerOptions": {**_NATIVE, **_GENERATED}, "include": ["src"]}
    _suffixed_workspace(
        tmp_path, {"exports": _CONDITIONS}, {"tsconfig.json": native}, "packages/web"
    )
    web = native if aliased else {"compilerOptions": _NATIVE, "include": ["src"]}
    _write(tmp_path, "packages/web/package.json", json.dumps({"name": "@x/web"}))
    _write(tmp_path, "packages/web/tsconfig.json", json.dumps(web))
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const b = 2;\n")
    _commit(tmp_path, "head")
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], [], paths=True) is aliased


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("entry", ["exports", "imports", "main"])
@pytest.mark.parametrize("project", ["packages/lib", "packages/app"], ids=["own", "inside"])
@pytest.mark.parametrize("resolution", ["NodeNext", "Node10"])
def test_sources_moved_takes_the_entries_a_package_s_own_files_import_it_by(
    tmp_path: Path, rewrite: bool, entry: str, project: str, resolution: str
) -> None:
    """`@x/lib`'s own `src/use.ts` imports `@x/lib`, or `#lib`, and the project is `lib`, or
    `app`, which holds `lib` in its directory and includes its sources. Under NodeNext the
    compiler resolves the name of the package nearest above the importing file by that
    package's `exports`, and a `#` import by its `imports`, with no link, and the rewrite
    writes no alias of a config's own package. The project sets `[".native", ""]`, so
    adding `src/index.native.ts` moves that import of `./src/index.js`, with the rewrite or
    without it. Node10 reads neither, and a package with only a `main` resolves no import
    of its own name so; `app`'s alias of a package's `exports` or `main`, under the
    rewrite, takes the file whatever the resolution. A file of a suffix the project does
    not set moves nothing."""
    lib = f"{project}/lib" if project == "packages/app" else project
    fields: dict[str, Any] = {
        "exports": {"exports": {".": "./src/index.js"}},
        "imports": {"imports": {"#lib": "./src/index.js"}},
        "main": {"main": "./src/index.js"},
    }[entry]
    _write(tmp_path, f"{lib}/package.json", json.dumps({"name": "@x/lib", **fields}))
    if project == "packages/app":
        _write(tmp_path, f"{project}/package.json", json.dumps({"name": "@x/app"}))
    options = {"moduleResolution": resolution, "moduleSuffixes": [".native", ""]}
    config = {"compilerOptions": options, "include": ["src", "lib/src"]}
    _write(tmp_path, f"{project}/tsconfig.json", json.dumps(config))
    _write(tmp_path, f"{lib}/src/index.ts", "export const f = 1;\n")
    spec = "#lib" if entry == "imports" else "@x/lib"
    _write(tmp_path, f"{lib}/src/use.ts", f'import {{ f }} from "{spec}";\nexport {{ f }};\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"{lib}/src/index.native.ts", "export const f = 2;\n")
    head = _commit(tmp_path, "native")
    added = [f"{lib}/src/index.native.ts"]
    moved = _MOD.sources_moved(tmp_path, base, added, [], [project], paths=rewrite)
    by_name = entry != "main" and resolution == "NodeNext"
    by_alias = rewrite and project == "packages/app" and entry != "imports"
    assert moved is (by_name or by_alias)
    _write(tmp_path, f"{lib}/src/index.web.ts", "export const f = 3;\n")
    _commit(tmp_path, "web")
    added = [f"{lib}/src/index.web.ts"]
    assert not _MOD.sources_moved(tmp_path, head, added, [], [project], paths=rewrite)


@pytest.mark.parametrize("emits", [False, True])
@pytest.mark.parametrize("imported", [False, True])
@pytest.mark.parametrize(
    ("exports", "out_dir"),
    [({"./*": "./dist/*.js"}, "dist"), ({"./feature": "./dist/esm/feature.js"}, "dist/esm")],
    ids=["pattern", "esm"],
)
def test_an_import_by_a_package_s_own_name_reads_an_output_path_as_a_source_where_it_emits(
    tmp_path: Path, emits: bool, imported: bool, exports: dict[str, str], out_dir: str
) -> None:
    """`@x/lib` exports `./*` as `./dist/*.js`, or `./feature` as `./dist/esm/feature.js`,
    and its own NodeNext config sets `rootDir` `src` with `outDir` the export's directory,
    or neither. Where it does, the compiler reads `dist/feature.js`, or
    `dist/esm/feature.js`, as `src/feature.ts`, the source it is emitted from
    (`tryLoadInputFileForPath`), so adding `src/feature.ts` moves an import of
    `@x/lib/feature` that `src/use.ts` makes by the package's name; where it does not, it
    reads the target alone, which the checkout lacks, and the window moves nothing. Nor
    does it where no source of the package names the package (`_naming_themselves`)."""
    _write(
        tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib", "exports": exports})
    )
    options: dict[str, Any] = {"module": "NodeNext"}
    if emits:
        options |= {"rootDir": "src", "outDir": out_dir}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/a.ts", "export const a = 1;\n")
    if imported:
        _write(tmp_path, "packages/lib/src/use.ts", 'import "@x/lib/feature";\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/feature.ts", "export const f = 1;\n")
    _commit(tmp_path, "feature")
    added = ["packages/lib/src/feature.ts"]
    moved = _MOD.sources_moved(tmp_path, base, added, [], ["packages/lib"], paths=False)
    assert moved is (emits and imported)


@pytest.mark.parametrize("emitted_moves", [False, True], ids=["nothing-moves", "emitted-moves"])
def test_the_own_name_check_reads_a_config_that_emits_first_and_skips_its_match(
    monkeypatch: pytest.MonkeyPatch, emitted_moves: bool
) -> None:
    """Configs that read an output path as their source (`_emitted`) are checked for more
    than those that do not, under the same suffixes and reach, so `_named_moving` reads them
    first: where they move nothing, it skips the others' check, and reads those of other
    suffixes; where they move the import, it reads the others too, for their projects.
    Each check runs once, in whatever order."""
    calls: list[Any] = []

    def moved(
        _root: Path, _rewrite: Any, _pkg: Any, how: Any, _window: Any, _link: bool, _at: Any
    ) -> bool:
        calls.append(how)
        return emitted_moves and how[1]

    monkeypatch.setattr(_MOD, "_named_moved", moved)
    pkg: tuple[str, Path, dict[str, Any]] = ("@x/lib", Path("/r/lib"), {})
    native, plain = frozenset({".native", ""}), frozenset({""})
    tries = {
        (native, False, False): {"a"},
        (native, True, False): {"b"},
        (plain, False, False): {"c"},
    }
    moving = _MOD._named_moving(Path("/r"), None, {pkg[1]: (pkg, tries)}, None, (), {})
    assert moving == ([(pkg, {"b"})] if emitted_moves else [])
    skipped = set() if emitted_moves else {(native, False, False)}
    assert sorted(calls, key=repr) == sorted(set(tries) - skipped, key=repr)


@pytest.mark.parametrize(
    "lib",
    ["packages/lib", ":lib", "packages/ca\rfe"],
    ids=["binary", "binary-under-pathspec-magic", "binary-carriage-return"],
)
def test_a_source_git_reads_as_binary_still_names_its_package(tmp_path: Path, lib: str) -> None:
    """`src/use.gen.ts` imports `@x/lib` by the package's own name, and `.gitattributes`
    reads it as binary (`-diff`); the package's directory is plain, begins with `:`, which
    a pathspec reads as magic, or holds a carriage return, which a window's list keeps
    (`_read_lines`) and a split of git's output into lines would end a line at. The check
    still finds the import, so adding `src/index.native.ts` under the config's
    `[".native", ""]` moves it, and the config check counts it."""
    _write(tmp_path, f"{lib}/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, f"{lib}/tsconfig.json", json.dumps({"compilerOptions": _NATIVE}))
    _write(tmp_path, f"{lib}/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, f"{lib}/src/use.gen.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, ".gitattributes", "*.gen.ts -diff\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"{lib}/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = [f"{lib}/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], [lib], paths=False)
    assert _run("has-config", tmp_path, added[0], "--base", base, lib).returncode == 0


def test_the_own_name_grep_reads_git_s_paths_as_the_file_names_the_scopes_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git grep` prints a path as the bytes git holds, and a package scope's directory is
    the name the walk of the checkout gives it (`os.fsdecode`): a hit in
    `packages/caf\\xe9`, whose name is not UTF-8, names that package. The hit is git's
    output, recorded, as a filesystem that holds UTF-8 names alone, such as APFS, refuses
    a directory of that name."""
    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    rewrite = importlib.import_module("scip_ts_paths")
    package = ("@x/lib", tmp_path / os.fsdecode(b"packages/caf\xe9"), _LIB_INDEX)
    hit = b'packages/caf\xe9/src/use.gen.ts\0"@x/lib\n'
    run = subprocess.run

    def recorded(args: list[str], *rest: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        if "grep" in args:
            return subprocess.CompletedProcess(args, 0, hit, b"")
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(_MOD.subprocess, "run", recorded)
    assert _MOD._naming_themselves(tmp_path, rewrite, [package], [package]) == {package[1]}


@pytest.mark.parametrize("status", [-9, 2, 128])
def test_an_own_name_grep_that_did_not_answer_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """`git grep` exits 0 where a file names a package and 1 where none does. Killed by a
    signal (a negative status here) or failed, it read less than the sources, so the check
    fails rather than answer that no source imports `@x/lib` by its own name."""
    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    rewrite = importlib.import_module("scip_ts_paths")
    package = ("@x/lib", tmp_path / "packages/lib", _LIB_INDEX)

    def stopped(args: list[str], *_rest: Any, **_kw: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, status, b"", b"")

    monkeypatch.setattr(_MOD.subprocess, "run", stopped)
    with pytest.raises(subprocess.CalledProcessError):
        _MOD._naming_themselves(tmp_path, rewrite, [package], [package])


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize(
    ("spec", "moves"),
    [
        (r'"\u0040x/lib"', True),
        (r"'@x\x2flib'", True),
        (r'"@x/li\u{62}"', True),
        (r'"\100x/lib"', True),
        ('"@x/\\\nlib"', True),
        ('"@x/\\\r\nlib"', True),
        (r"`\u0040x/lib`", True),
        (r'"\u0023lib"', True),
        (r'"\u0040x/other"', False),
        (r'"\n"', False),
    ],
    ids=[
        "unicode-first",
        "hex-middle",
        "braced-last",
        "octal",
        "line-continuation",
        "crlf-continuation",
        "template",
        "hash-import",
        "other-name",
        "newline",
    ],
)
def test_an_import_by_a_package_s_own_name_counts_however_its_literal_escapes_it(
    tmp_path: Path, rewrite: bool, spec: str, moves: bool
) -> None:
    """`@x/lib`'s `src/use.ts` imports `@x/lib`, or `#lib`, by a literal that spells a
    character with an escape: first, in the middle or last, by a code point, a hex or
    octal escape, a line continuation, in a template. The compiler resolves the value
    the escapes spell (tsc 5.9.3), so adding `src/index.native.ts` under NodeNext and
    `[".native", ""]` moves the import, with the rewrite or without it. An escaped
    literal that spells another name moves nothing."""
    manifest = {"name": "@x/lib", "type": "module", "exports": {".": "./src/index.js"}}
    manifest["imports"] = {"#lib": "./src/index.js"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    use = tmp_path / "packages/lib/src/use.ts"
    use.write_bytes(f"export const m = import({spec});\n".encode())
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    paths = ["--workspace-paths"] if rewrite else []
    added = "packages/lib/src/index.native.ts"
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/lib")
    assert out.returncode == (0 if moves else 1), out.stderr


def test_a_package_directory_named_with_a_newline_still_names_its_package(tmp_path: Path) -> None:
    """`@x/lib` lies in a directory whose name holds a newline, and its `src/use.ts` holds
    a literal with a NUL byte before it imports `@x/lib` by the package's own name. The
    grep writes each path and match as they are, so the check still finds the import, and
    adding `src/index.native.ts` under the config's `[".native", ""]` moves it."""
    lib = "packages/li\nb"
    _write(tmp_path, f"{lib}/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, f"{lib}/tsconfig.json", json.dumps({"compilerOptions": _NATIVE}))
    _write(tmp_path, f"{lib}/src/index.ts", "export const f = 1;\n")
    use = b'export const z = "\\t\0";\nimport { f } from "@x/lib";\nexport { f };\n'
    (tmp_path / lib / "src/use.ts").write_bytes(use)
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"{lib}/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = [f"{lib}/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], [lib], paths=False)


# a user's git config that colours `git grep`'s output, writes each match's line and
# column and each path from the repository's top, and reads a pattern as Perl's
_GIT_CONFIG_HAZARDS = (
    "[color]\n\tui = always\n"
    "[grep]\n\tlineNumber = true\n\tcolumn = true\n\tfullName = true\n\tpatternType = perl\n"
)


def test_the_own_name_grep_reads_past_the_user_s_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's git config sets `color.ui`, `grep.lineNumber`, `grep.column`,
    `grep.fullName` and `grep.patternType`. The own-name grep sets each back, so
    `src/use.ts`'s import of `@x/lib` still counts: adding `src/index.native.ts` under
    `[".native", ""]` moves it, and a read from `packages`, below the repository's top
    and above the package, finds it by the path from there."""
    repo, lib = tmp_path / "repo", (tmp_path / "repo/packages/lib").resolve()
    _write(repo, "packages/lib/package.json", json.dumps(_LIB_INDEX))
    _write(repo, "packages/lib/tsconfig.json", json.dumps({"compilerOptions": _NATIVE}))
    _write(repo, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(repo, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(repo, "base")
    _write(repo, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(repo, "native")
    (tmp_path / "gitconfig").write_text(_GIT_CONFIG_HAZARDS)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    added = "packages/lib/src/index.native.ts"
    out = _run("has-config", repo, added, "--base", base, "packages/lib")
    assert out.returncode == 0, out.stderr
    rewrite = _MOD._rewrite()
    below = (repo / "packages").resolve()  # below the repository's top, above the package
    scopes = rewrite.package_scopes(below)
    assert _MOD._naming_themselves(below, rewrite, scopes, scopes) == {lib}


def test_the_own_name_pattern_reads_a_literal_whole_whichever_alternative_matches() -> None:
    """The grep reads each name after a quote, and each literal holding a backslash, in
    one alternation (`_own_name_pattern`): git's engine takes the longest match, a
    backtracking one the first alternative that matches. Each match runs on to the
    literal's next quote either way, so Python's engine, which takes the first, reads
    `"@x/lib-extra"` whole beside `@x/lib`, and an escaped literal too."""
    pattern = re.compile(_MOD._own_name_pattern(["@x/lib", "@x/lib-extra", "#"]))
    line = r"""import "@x/lib-extra"; import '@x/lib\u002dextra'; import(`#a/b`); f("\n");"""
    found = [match.group() for match in pattern.finditer(line)]
    assert found == ['"@x/lib-extra', r"'@x/lib\u002dextra", "`#a/b", r'"\n']


@pytest.mark.parametrize("known", [True, False], ids=["node16", "unknown-options"])
def test_an_import_by_a_package_s_own_name_reads_its_fields_only_where_exports_may_be_unread(
    tmp_path: Path, known: bool
) -> None:
    """`@x/lib` has `exports` and `types` beside them, a hoisted `node_modules/@x/lib` leads
    back to it, and `src/use.ts` imports `@x/lib`. Under Node16 the compiler resolves the
    package's own name by its `exports` alone, so adding the file `types` names moves
    nothing. Where the config extends one the check cannot read, its resolution may be
    Node10, which reads `types` through the link: the window moves the import."""
    manifest = {"name": "@x/lib", "exports": {".": "./src/index.js"}, "types": "./types/main.d.ts"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/base.json", "{not json")
    config = {"compilerOptions": _NATIVE} if known else {"extends": "./base.json"}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, ".gitignore", "node_modules/\n")
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/types/main.d.ts", "export declare const f: number;\n")
    _commit(tmp_path, "types")
    added = ["packages/lib/types/main.d.ts"]
    moved = _MOD.sources_moved(tmp_path, base, added, [], ["packages/lib"], paths=False)
    assert moved is not known


@pytest.mark.parametrize("projects", [[], ["."]], ids=["no-member-list", "member"])
def test_a_hash_import_reads_the_imports_of_a_package_scope_with_no_name(
    tmp_path: Path, projects: list[str]
) -> None:
    """The checkout's `package.json` names no package but maps `#lib` to `./src/lib.js`,
    and its NodeNext config sets `[".native", ""]`: the compiler resolves `src/use.ts`'s
    import of `#lib` by the nearest `package.json`, named or not, so adding
    `src/lib.native.ts` moves it, with a member list or without one."""
    root = {"private": True, "type": "module", "imports": {"#lib": "./src/lib.js"}}
    _write(tmp_path, "package.json", json.dumps(root))
    _write(tmp_path, "tsconfig.json", json.dumps({"compilerOptions": _NATIVE}))
    _write(tmp_path, "src/lib.ts", "export const f = 1;\n")
    _write(tmp_path, "src/use.ts", 'import { f } from "#lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "src/lib.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    assert _MOD.sources_moved(tmp_path, base, ["src/lib.native.ts"], [], projects, paths=False)


@pytest.mark.parametrize(
    "mark",
    [b"", b"\xef\xbb\xbf", b"\xff\xfe"],
    ids=["unmarked", "utf8-byte-order-mark", "utf16-byte-order-mark"],
)
def test_a_hash_import_reads_a_package_json_after_its_byte_order_mark(
    tmp_path: Path, mark: bytes
) -> None:
    """`packages/lib`'s `package.json` maps `#feature` to `./src/index.js` behind a UTF-8
    byte order mark, a UTF-16 one or none, and its NodeNext config, the project the pass
    names, sets `[".native", ""]`: the compiler reads the manifest past the mark, so
    adding `src/index.native.ts` moves `src/use.ts`'s import of `#feature`, which the
    config check counts."""
    text = json.dumps({"name": "@x/lib", "imports": {"#feature": "./src/index.js"}})
    raw = mark + text.encode("utf-16-le" if mark == b"\xff\xfe" else "utf-8")
    (tmp_path / "packages/lib").mkdir(parents=True)
    (tmp_path / "packages/lib/package.json").write_bytes(raw)
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    options["moduleSuffixes"] = [".native", ""]
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    use = 'import { f } from "#feature";\nexport { f };\n'
    _write(tmp_path, "packages/lib/src/use.ts", use)
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = "packages/lib/src/index.native.ts"
    assert _run("has-config", tmp_path, added, "--base", base, "packages/lib").returncode == 0


@pytest.mark.parametrize("spec", ["#feature", "@x/lib"], ids=["hash-import", "own-name"])
@pytest.mark.parametrize(
    "codec", ["utf-8", "utf-16-le", "utf-16-be"], ids=["utf8", "utf16-le", "utf16-be"]
)
def test_an_own_name_import_counts_in_a_source_behind_a_utf16_byte_order_mark(
    tmp_path: Path, spec: str, codec: str
) -> None:
    """`packages/lib`'s `src/use.ts` imports `#feature`, which its `package.json` maps to
    `./src/index.js`, or `@x/lib`, which it exports as that file, in UTF-8 or in UTF-16
    behind a byte order mark, little- or big-endian, and its NodeNext config sets
    `[".native", ""]`. The compiler decodes a source behind a UTF-16 mark as UTF-16
    (tsc 5.9.3), so adding `src/index.native.ts` moves the import in each encoding, which
    the config check counts, though the grep's pattern spells UTF-8 text alone."""
    manifest = {"name": "@x/lib", "type": "module", "exports": {".": "./src/index.js"}}
    manifest["imports"] = {"#feature": "./src/index.js"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    options["moduleSuffixes"] = [".native", ""]
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    mark = "" if codec == "utf-8" else "\ufeff"  # U+FEFF, the byte order mark
    use = f'{mark}import {{ f }} from "{spec}";\nexport {{ f }};\n'
    (tmp_path / "packages/lib/src/use.ts").write_bytes(use.encode(codec))
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = "packages/lib/src/index.native.ts"
    out = _run("has-config", tmp_path, added, "--base", base, "packages/lib")
    assert out.returncode == 0, out.stderr


# a `package.json` the compiler reads as a config, past a comment and a trailing comma
_JSONC_LIB = '{ // a comment\n  "name": "@x/lib", "imports": {"#feature": "./src/index.js"},\n}\n'


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize(
    ("ending", "space"),
    [("\n", " "), ("\r", " "), ("\r\n", " "), ("\u2028", " "), ("\u2029", "\u00a0"), ("\n", "\v")],
    ids=["lf", "cr", "crlf", "line-separator", "paragraph-separator-nbsp", "lf-vertical-tab"],
)
def test_a_hash_import_reads_a_package_json_with_comments_and_a_trailing_comma(
    tmp_path: Path, rewrite: bool, ending: str, space: str
) -> None:
    """`packages/lib`'s `package.json` holds a comment and a trailing comma, its lines end
    with a line feed, a carriage return or both, or a line or paragraph separator, which
    each end a line comment, and it is indented with a space, a no-break space or a
    vertical tab, which the compiler's scanner reads as whitespace. The compiler reads
    such a file past them as it reads a config (tsc 5.9.3), and so maps `#feature` to
    `./src/index.js`; its NodeNext config sets `[".native", ""]`. Adding
    `src/index.native.ts` moves `src/use.ts`'s import of `#feature`, with the rewrite or
    without it, which the config check counts."""
    text = _JSONC_LIB.replace("\n", ending).replace("  ", space * 2)
    (tmp_path / "packages/lib").mkdir(parents=True)
    (tmp_path / "packages/lib/package.json").write_bytes(text.encode())
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    paths = ["--workspace-paths"] if rewrite else []
    added = "packages/lib/src/index.native.ts"
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/lib")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("root_manifest", [False, True], ids=["no-root-manifest", "root-manifest"])
def test_a_hash_import_counts_for_the_root_config_with_no_member_list(
    tmp_path: Path, root_manifest: bool, rewrite: bool
) -> None:
    """The checkout's `tsconfig.json`, which discovery reads as one project, so the pass
    has no member list, includes `packages/lib/src` under NodeNext and `[".native", ""]`.
    `lib` maps `#feature` to `./src/index.js`, which its `src/use.ts` imports, so adding
    `src/index.native.ts` moves that import (tsc 5.9.3 `--traceResolution`), whether a
    `package.json` lies beside the root config or not: the window names the root config,
    of no project, with the paths rewrite or without it, and `has-config --discovered`
    counts it."""
    if root_manifest:
        _write(tmp_path, "package.json", json.dumps({"private": True}))
    manifest = {"name": "@x/lib", "imports": {"#feature": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    options |= {"moduleSuffixes": [".native", ""]}
    config = {"compilerOptions": options, "include": ["packages/lib/src"]}
    _write(tmp_path, "tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    assert discover_umbrella_projects(tmp_path) == []
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved_for(tmp_path, base, added, [], [], paths=rewrite) == (
        False,
        frozenset({""}),
    )
    flags = ["--discovered", "--base", base, *(["--workspace-paths"] if rewrite else [])]
    out = _run("has-config", tmp_path, added[0], *flags)
    assert out.returncode == 0, out.stderr


_ARBITRARY = {"allowArbitraryExtensions": True}


@pytest.mark.parametrize(
    ("field", "target", "declaration", "options"),
    [
        ("imports", "./src/index.css", "src/index.d.css.ts", _ARBITRARY),
        ("imports", "./src/index.css", "src/index.d.css.ts", {}),
        ("imports", "./src/data.json", "src/data.d.json.ts", _ARBITRARY),
        (
            "imports",
            "./src/index.css",
            "src/index.d.css.native.ts",
            {**_ARBITRARY, "moduleSuffixes": [".native", ""]},
        ),
        ("exports", "./src/index.module.css", "src/index.module.d.css.ts", _ARBITRARY),
    ],
    ids=["css", "css-not-allowed", "json", "css-native-suffix", "own-name-export"],
)
def test_a_target_of_another_extension_resolves_to_its_declaration_of_that_extension(
    tmp_path: Path, field: str, target: str, declaration: str, options: dict[str, Any]
) -> None:
    """`lib`, the NodeNext project the pass names, maps `#feature`, or its own export
    `./feature`, to a `.css` or `.json` target and then `./src/fallback.js`, and its
    `src/use.ts` imports it. The compiler strips an extension neither TypeScript's nor
    JavaScript's from a target and tries `<name>.d<extension>.ts`, each module suffix
    before its last `.ts`, before the next target (tsc 5.9.3 `--traceResolution`), so adding
    `src/index.d.css.ts` moves the import off `src/fallback.ts`. It does so whether
    `allowArbitraryExtensions` is set or not: without it the compiler resolves the import
    to the file all the same and reports TS6263. `has-config` counts the window."""
    entry = {"#feature": [target, "./src/fallback.js"]}
    if field == "exports":
        entry = {"./feature": entry["#feature"]}
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib", field: entry}))
    nodenext = {"module": "NodeNext", "moduleResolution": "NodeNext", **options}
    config = {"compilerOptions": nodenext, "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/fallback.ts", "export const f = 1;\n")
    spec = "#feature" if field == "imports" else "@x/lib/feature"
    _write(tmp_path, "packages/lib/src/use.ts", f'import {{ f }} from "{spec}";\nexport {{ f }};\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, f"packages/lib/{declaration}", "export declare const f: 2;\n")
    _commit(tmp_path, "declared")
    added = f"packages/lib/{declaration}"
    out = _run("has-config", tmp_path, added, "--base", base, "packages/lib")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("hoisted", [False, True], ids=["unlinked", "hoisted-link"])
def test_a_package_linked_back_to_itself_imports_its_own_name_by_every_entry(
    tmp_path: Path, hoisted: bool
) -> None:
    """Under Node10, which reads no `exports`, `@x/lib`'s `src/use.ts` imports `@x/lib`
    through a hoisted `node_modules/@x/lib` that leads back to the package, by its `main`
    `./src/index.js`, though its `exports` names no `.`. `lib` sets `[".native", ""]`, so
    adding `src/index.native.ts` moves the import; with no link, Node10 resolves no import
    of the package's own name."""
    manifest = {"name": "@x/lib", "main": "./src/index.js", "exports": {"./f": "./src/f.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    options = {"moduleResolution": "Node10", "moduleSuffixes": [".native", ""]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"compilerOptions": options}))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    if hoisted:
        _write(tmp_path, ".gitignore", "node_modules/\n")
        (tmp_path / "node_modules/@x").mkdir(parents=True)
        (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = ["packages/lib/src/index.native.ts"]
    moved = _MOD.sources_moved(tmp_path, base, added, [], ["packages/lib"], paths=False)
    assert moved is hoisted


def _ranged_settings(root: Path, suffixes: list[str], scope: str = "@x") -> None:
    """Install `settings` in `scope`, `@x/settings` by default, whose `typesVersions` maps
    `base` to `v4/base.json`, which sets NodeNext and the module suffixes `suffixes`, for
    TypeScript 4.0 and later, a range the check does not test (`_extended_place`): a
    config that extends its `base`, `@x/settings/base`, builds under those suffixes (tsc
    5.9.3), which are unknown to the check."""
    versions = {">=4.0": {"base": ["./v4/base.json"]}}
    settings = {"name": f"{scope}/settings", "typesVersions": versions}
    at = f"node_modules/{scope}/settings"
    _write(root, f"{at}/package.json", json.dumps(settings))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    _write(root, f"{at}/base.json", json.dumps({"compilerOptions": options}))
    ranged = {"compilerOptions": {**options, "moduleSuffixes": suffixes}}
    _write(root, f"{at}/v4/base.json", json.dumps(ranged))
    _write(root, ".gitignore", "node_modules/\n")


@pytest.mark.parametrize(
    ("suffixes", "adds"),
    [([".native", ""], "index.native.ts"), (["/native", ""], "native.ts")],
    ids=["suffix", "suffix-directory"],
)
@pytest.mark.parametrize("where", ["packages/lib", "."], ids=["nested", "root"])
def test_a_main_naming_the_package_s_own_directory_counts_under_suffixes_unknown(
    tmp_path: Path, where: str, suffixes: list[str], adds: str
) -> None:
    """`@x/lib`, in `packages/lib` or at the checkout's root, sets `"main": "."`, which the
    compiler reads as the package's own directory, and a `node_modules/@x/lib` leads back
    to it. Its config extends `@x/settings/base`, under suffixes the check cannot read,
    `[".native", ""]` or `["/native", ""]`, so `src/use.ts`'s import of `@x/lib` takes no
    file at the base and the `index.native.ts`, or the `native.ts`, the window adds in the
    package's directory (tsc 5.9.3). The check reads the main as a name `.` before an
    extension, which under unknown suffixes takes any module of its directory, so the
    window moves the import of the package's project."""
    _ranged_settings(tmp_path, suffixes)
    top = "" if where == "." else f"{where}/"
    to = os.path.relpath(tmp_path / where, tmp_path / "node_modules/@x")
    (tmp_path / "node_modules/@x/lib").symlink_to(to)
    _write(tmp_path, f"{top}package.json", json.dumps({"name": "@x/lib", "main": "."}))
    config = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, f"{top}tsconfig.json", json.dumps(config))
    _write(tmp_path, f"{top}src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = f"{top}{adds}"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    projects = [] if where == "." else [where]
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], projects, paths=False)
    assert moved == (False, frozenset({"" if where == "." else where}))
    flags = projects or ["--discovered"]
    out = _run("has-config", tmp_path, added, "--base", base, *flags)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    ("suffix", "window"),
    [("/native", "native.ts"), ("/x/native", "x/native.ts"), ("/x/native", "x")],
    ids=["in-the-directory", "below-it", "relinked-below-it"],
)
@pytest.mark.parametrize("where", ["packages/lib", "."], ids=["nested", "root"])
def test_an_import_through_a_link_back_takes_any_module_of_the_package_under_suffixes_unknown(
    tmp_path: Path, where: str, suffix: str, window: str
) -> None:
    """`@x/lib`, in `packages/lib` or at the checkout's root, names no entry, and a
    `node_modules/@x/lib` leads back to it. Its config extends `@x/settings/base`, under
    `[suffix, ""]` the check cannot read, and through the link the compiler tries the
    package's own path as a file before its directory, each suffix after it, so
    `src/use.ts`'s import of `@x/lib` takes no file at the base and, at the head, the
    `native.ts` the window adds in the package under `/native`, or under `/x/native` the
    `x/native.ts` it adds, or that the directory link `x` leads to once the window
    retargets it from `v1` to `v2` (tsc 5.9.3): under unknown suffixes the window moves
    the import of the package's project for any module it adds below the package, or a
    link it changes there."""
    _ranged_settings(tmp_path, [suffix, ""])
    top = "" if where == "." else f"{where}/"
    to = os.path.relpath(tmp_path / where, tmp_path / "node_modules/@x")
    (tmp_path / "node_modules/@x/lib").symlink_to(to)
    _write(tmp_path, f"{top}package.json", json.dumps({"name": "@x/lib"}))
    config = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, f"{top}tsconfig.json", json.dumps(config))
    _write(tmp_path, f"{top}src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    changed = f"{top}{window}"
    if window == "x":
        _write(tmp_path, f"{top}v1/other.ts", "export const g = 1;\n")
        _write(tmp_path, f"{top}v2/native.ts", "export const f = 2;\n")
        (tmp_path / changed).symlink_to("v1")
    base = _commit(tmp_path, "base")
    if window == "x":
        (tmp_path / changed).unlink()
        (tmp_path / changed).symlink_to("v2")
    else:
        _write(tmp_path, changed, "export const f = 2;\n")
    _commit(tmp_path, "head")
    projects = [] if where == "." else [where]
    moved = _MOD.sources_moved_for(tmp_path, base, [changed], [], projects, paths=False)
    assert moved == (False, frozenset({"" if where == "." else where}))
    flags = projects or ["--discovered"]
    out = _run("has-config", tmp_path, changed, "--base", base, *flags)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked-back"])
def test_an_import_through_a_link_back_takes_a_module_a_link_in_the_package_leads_out_to(
    tmp_path: Path, linked: bool
) -> None:
    """`@x/lib` lies in `packages/lib`, names no entry, and holds a tracked directory link
    `x` to `ext/`, outside it, which holds `other.ts`. Its config extends
    `@x/settings/base`, under `["/x/native", ""]` the check cannot read. Where a
    `node_modules/@x/lib` leads back to the package, the compiler tries the package's own
    path as a file through it, each suffix after it, so `src/use.ts`'s import of `@x/lib`
    takes no file at the base and, through `x`, the `ext/native.ts` the window adds at the
    head (tsc 5.9.3): the window moves the import of the package's project, as it does
    for a module it adds below the package. With no link back the import takes no file at
    either end, and the window moves nothing."""
    _ranged_settings(tmp_path, ["/x/native", ""])
    if linked:
        (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    config = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, "ext/other.ts", "export const g = 1;\n")
    (tmp_path / "packages/lib/x").symlink_to("../../ext")
    base = _commit(tmp_path, "base")
    added = "ext/native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/lib"], paths=False)
    assert moved == (False, frozenset({"packages/lib"} if linked else ()))
    out = _run("has-config", tmp_path, added, "--base", base, "packages/lib")
    assert out.returncode == (0 if linked else 1), out.stderr


@pytest.mark.parametrize("importer", ["packages/lib", "packages/app"], ids=["own", "other"])
@pytest.mark.parametrize("kind", ["directory", "file"])
def test_an_import_through_a_link_takes_a_module_a_link_the_head_leaves_dangling_led_to(
    tmp_path: Path, importer: str, kind: str
) -> None:
    """`@x/lib` lies in `packages/lib`, names no entry, holds a tracked directory link `x`
    to `ext/`, outside it, and a `node_modules/@x/lib` leads back to it. `ext/native.ts` is
    the only file of `ext/`, and the window deletes it, so the head holds no `ext/` and
    leaves `x` dangling. `src/use.ts` of `lib`, or of `app`, imports `@x/lib` under a
    config that extends `@x/settings/base`, under `["/x/native", ""]` the check cannot
    read: through the link the compiler tries the package's own path as a file, each
    suffix after it, so the import takes `ext/native.ts` through `x` at the base and no
    file at the head (tsc 5.9.3), which moves it, as where `ext/` keeps another file. A
    file link `x.ts` to `ext/x.ts`, under `["/x", ""]`, leaves the same when the window
    deletes `ext/x.ts` and keeps `ext/other.ts`."""
    _ranged_settings(tmp_path, ["/x/native", ""] if kind == "directory" else ["/x", ""])
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    if importer == "packages/app":
        _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    config = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, f"{importer}/tsconfig.json", json.dumps(config))
    _write(tmp_path, f"{importer}/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    deleted = "ext/native.ts" if kind == "directory" else "ext/x.ts"
    _write(tmp_path, deleted, "export const f = 2;\n")
    if kind == "directory":
        (tmp_path / "packages/lib/x").symlink_to("../../ext")
    else:
        _write(tmp_path, "ext/other.ts", "export const g = 1;\n")
        (tmp_path / "packages/lib/x.ts").symlink_to("../../ext/x.ts")
    base = _commit(tmp_path, "base")
    (tmp_path / deleted).unlink()
    if kind == "directory":
        (tmp_path / "ext").rmdir()
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [], [deleted], [importer], paths=False)
    own = importer == "packages/lib"
    assert moved == (not own, frozenset({importer} if own else ()))
    out = _run(
        "has-config", tmp_path, deleted, "--base", base, importer, listed_as="--deleted-file-list"
    )
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("name", [".x", "node_modules"])
def test_a_looping_link_of_a_name_the_walk_leaves_out_fails_no_window(
    tmp_path: Path, name: str
) -> None:
    """`@x/lib` lies in `packages/lib`, a `node_modules/@x/lib` leads back to it, and
    `src/use.ts` imports it under `["/x/native", ""]` the check cannot read. The package
    holds a link named `.x` or `node_modules` that leads to itself, which no stat can
    follow: the walk of the links below the package lists `.x` among the files and goes
    on, and the read of the packages its `node_modules` leads to (`_Links`) passes over
    the loop, so the `native.ts` a window adds in the package moves the import, as any
    module below it does, and the check answers."""
    _ranged_settings(tmp_path, ["/x/native", ""])
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    config = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    (tmp_path / "packages/lib" / name).symlink_to(name)
    base = _commit(tmp_path, "base")
    added = "packages/lib/native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/lib"], paths=False)
    assert moved == (False, frozenset({"packages/lib"}))
    out = _run("has-config", tmp_path, added, "--base", base, "packages/lib")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    "name",
    ["feature", ".feature", ".hidden/feature"],
    ids=["plain", "dot-link", "in-a-dot-directory"],
)
def test_an_import_by_a_package_s_own_name_takes_a_module_a_link_below_a_pattern_root_leads_to(
    tmp_path: Path, name: str
) -> None:
    """`@x/lib` lies in `packages/lib` and exports `./*` through `./src/*.js`, its own
    config sets NodeNext and `[".native", ""]`, and `src/feature`, `src/.feature` or
    `src/.hidden/feature` is a link to `ext/`, outside the package, which holds `api.ts`.
    `src/use.ts` imports `@x/lib/feature/api`, `@x/lib/.feature/api` or
    `@x/lib/.hidden/feature/api`, which takes `ext/api.ts` through the link at the base
    and the `ext/api.native.ts` the window adds beside it at the head (tsc 5.9.3): the
    window moves the import of the package's project, the member is selected and the
    config check counts the window, whether the link's name or a directory's on the way to
    it begins with a dot or not."""
    lib = {"name": "@x/lib", "exports": {"./*": "./src/*.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({**config, "include": ["src"]}))
    use = f'import {{ f }} from "@x/lib/{name}/api";\nexport {{ f }};\n'
    _write(tmp_path, "packages/lib/src/use.ts", use)
    _write(tmp_path, "ext/api.ts", "export const f = 1;\n")
    link = tmp_path / "packages/lib/src" / name
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(os.path.relpath(tmp_path / "ext", link.parent))
    base = _commit(tmp_path, "base")
    added = "ext/api.native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/lib"], paths=False)
    assert moved == (False, frozenset({"packages/lib"}))
    assert _selected(tmp_path, ["packages/lib"], added, base=base) == ["packages/lib"]
    out = _run("has-config", tmp_path, added, "--base", base, "packages/lib")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("importer", [False, True], ids=["unlinked", "importer"])
def test_an_import_of_a_package_under_suffixes_unknown_reads_its_path_as_a_file_by_a_link(
    tmp_path: Path, importer: bool
) -> None:
    """`@x/lib` lies in `packages/lib`, and the configs that import it extend
    `@x/settings/base`, under `["/native", ""]` the check cannot read. `app`'s import of it
    through a `node_modules/@x/lib` link takes `index.ts` at the base and the `native.ts`
    the window adds in the package (tsc 5.9.3), which moves the import, as any module
    below a package such a config takes does. With no link, `lib`'s own import of
    `@x/lib`, by its `exports` `./index.js`, takes no file at either end, as the compiler
    reads the package's path as a file through a link alone: the window moves nothing."""
    _ranged_settings(tmp_path, ["/native", ""])
    config = {"extends": "@x/settings/base", "include": ["src"]}
    use = 'import { f } from "@x/lib";\nexport { f };\n'
    if importer:
        (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
        _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
        _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
        _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
        _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
        _write(tmp_path, "packages/app/src/use.ts", use)
        project = "packages/app"
    else:
        manifest = {"name": "@x/lib", "exports": {".": "./index.js"}}
        _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
        _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
        _write(tmp_path, "packages/lib/src/use.ts", use)
        project = "packages/lib"
    base = _commit(tmp_path, "base")
    added = "packages/lib/native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], [project], paths=False)
    assert moved == (importer, frozenset())
    out = _run("has-config", tmp_path, added, "--base", base, project)
    assert out.returncode == (0 if importer else 1), out.stderr


@pytest.mark.parametrize("exports", [False, True], ids=["no-exports", "exports"])
@pytest.mark.parametrize("resolution", ["Node10", "Bundler", "NodeNext"])
@pytest.mark.parametrize(
    "importer", ["packages/lib", ".", "packages/app"], ids=["own", "root", "other"]
)
def test_an_import_through_a_link_reads_the_package_s_path_as_a_file_under_a_suffix(
    tmp_path: Path, importer: str, resolution: str, exports: bool
) -> None:
    """`@x/lib`, in `packages/lib` or at the checkout's root, holds `index.ts`, and a
    `node_modules/@x/lib` leads to it. `src/use.ts` of `lib`, or of the root, or of `app`,
    imports `@x/lib` through the link under a config that sets `["/native", ""]`, which
    the check reads. The compiler tries the package's own path as a file before its
    directory, a suffix after it, under Node10, and where the package has no `exports`
    under `bundler`, and under `nodenext` from a file of CommonJS format, as `src/use.ts`
    is: the import takes `index.ts` at the base and the `native.ts` the window adds beside
    it at the head, which moves it (tsc 5.9.3). Where the compiler reads the `exports`
    instead, the import takes `index.ts` at both ends, and the check, which does not know
    the resolution of the configs that take the package, counts it all the same: it
    rebuilds more, never less."""
    module = {"Node10": "CommonJS", "Bundler": "Preserve", "NodeNext": "NodeNext"}[resolution]
    options = {"module": module, "moduleResolution": resolution}
    config = {"compilerOptions": {**options, "moduleSuffixes": ["/native", ""]}}
    where = "." if importer == "." else "packages/lib"
    top = "" if where == "." else f"{where}/"
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    to = os.path.relpath(tmp_path / where, tmp_path / "node_modules/@x")
    (tmp_path / "node_modules/@x/lib").symlink_to(to)
    _write(tmp_path, ".gitignore", "node_modules/\n")
    manifest = {"name": "@x/lib", **({"exports": {".": "./index.js"}} if exports else {})}
    _write(tmp_path, f"{top}package.json", json.dumps(manifest))
    _write(tmp_path, f"{top}index.ts", "export const f = 1;\n")
    user = "" if importer == "." else f"{importer}/"
    if importer == "packages/app":
        _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    _write(tmp_path, f"{user}tsconfig.json", json.dumps({**config, "include": ["src"]}))
    _write(tmp_path, f"{user}src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = f"{top}native.ts"
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    projects = [] if importer == "." else [importer]
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], projects, paths=False)
    out = _run("has-config", tmp_path, added, "--base", base, *(projects or ["--discovered"]))
    if importer == "packages/app":
        assert moved == (True, frozenset())
    else:
        assert moved == (False, frozenset({"" if importer == "." else importer}))
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("window", ["added", "deleted", "relinked", "target-deleted"])
@pytest.mark.parametrize(
    ("package", "suffixes", "file"),
    [
        ("lib", None, "lib.ts"),
        ("lib", [".native", ""], "lib.native.ts"),
        ("lib", ["/native", ""], "lib/native.ts"),
        ("chart.js", None, "chart.ts"),
        ("chart.js", [".native", ""], "chart.native.ts"),
        ("lib.v2", None, "lib.d.v2.ts"),
    ],
    ids=["no-suffix", "suffix", "suffix-directory", "js-name", "js-name-suffix", "other-name"],
)
def test_an_import_through_a_scope_link_reads_the_package_s_path_as_a_file_beside_it(
    tmp_path: Path, package: str, suffixes: list[str] | None, file: str, window: str
) -> None:
    """`@x/<package>` lies in `packages/<package>` and holds `index.ts`, and
    `node_modules/@x` is a link to `packages`. `app`'s `src/use.ts` imports it under Node10,
    and `suffixes` or none: the compiler tries `node_modules/@x/<package>` as a file before
    its directory, the suffix and the extension after it as text, which through the scope's
    link is, for `lib`, `packages/lib.ts`, beside the package, `packages/lib.native.ts`
    under `.native` and `packages/lib/native.ts` under `/native`. It strips a known
    extension from the name first, so for `chart.js` it tries `packages/chart.ts`, or
    `packages/chart.native.ts` under `.native`, before `packages/chart.js.ts`, and it reads
    the text after another name's last dot as an extension, so for `lib.v2` it tries the
    declaration `packages/lib.d.v2.ts`. The import takes that `file` at one end and
    `index.ts` at the other, where the window adds it or deletes it, takes `ext/a.ts` and
    `ext/b.ts` where the window retargets a link of that name from one to the other, and
    `ext/a.ts` and `index.ts` where it deletes the `ext/a.ts` such a link leads to (tsc
    5.9.3), which moves the import."""
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, f"packages/{package}/package.json", json.dumps({"name": f"@x/{package}"}))
    _write(tmp_path, f"packages/{package}/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    options |= {"moduleSuffixes": suffixes} if suffixes else {}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    use = f'import {{ f }} from "@x/{package}";\nexport {{ f }};\n'
    _write(tmp_path, "packages/app/src/use.ts", use)
    changed = tmp_path / "packages" / file
    if window in ("relinked", "target-deleted"):
        _write(tmp_path, "ext/a.ts", "export const f = 2;\n")
        _write(tmp_path, "ext/b.ts", "export const f = 3;\n")
        changed.symlink_to(os.path.relpath(tmp_path / "ext/a.ts", changed.parent))
    elif window == "deleted":
        changed.write_text("export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if window == "relinked":
        changed.unlink()
        changed.symlink_to(os.path.relpath(tmp_path / "ext/b.ts", changed.parent))
    elif window == "target-deleted":
        (tmp_path / "ext/a.ts").unlink()
    elif window == "deleted":
        changed.unlink()
    else:
        changed.write_text("export const f = 2;\n")
    _commit(tmp_path, "head")
    deletes = window in ("deleted", "target-deleted")
    path = "ext/a.ts" if window == "target-deleted" else f"packages/{file}"
    added, deleted = ([], [path]) if deletes else ([path], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, path, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize("own", [False, True], ids=["other", "own"])
@pytest.mark.parametrize("unknown", [False, True], ids=["node10", "suffixes-unknown"])
@pytest.mark.parametrize(
    ("real", "name"),
    [("libs/lib", "lib"), ("packages/ui-kit", "ui")],
    ids=["linked-package", "renamed-package"],
)
def test_an_import_through_a_scope_link_reads_the_package_s_path_as_a_file_beside_its_entry(
    tmp_path: Path, real: str, name: str, unknown: bool, own: bool, deletes: bool
) -> None:
    """`node_modules/@x` is a link to `packages`, and `packages/<name>` a link to `real`,
    where `@x/<name>` lies: `libs/lib` for `@x/lib`, or `packages/ui-kit` for `@x/ui`.
    `src/use.ts` of `app`, or of the package, imports it under Node10, or under a config
    that extends `@s/settings/base`, under `[".native", ""]` the check cannot read. The
    compiler adds the suffix and the extension to the path of the entry
    `node_modules/@x/<name>` and follows the scope's link, so it tries `packages/lib.ts`,
    or `packages/lib.native.ts`, beside the link that leads to the package, not
    `libs/lib.ts` beside the package: the import takes that file at one end and
    `index.ts` at the other, where the window adds it or deletes it (tsc 5.9.3), which
    moves the import."""
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, f"{real}/package.json", json.dumps({"name": f"@x/{name}"}))
    _write(tmp_path, f"{real}/index.ts", "export const f = 1;\n")
    link = tmp_path / "packages" / name
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(os.path.relpath(tmp_path / real, link.parent))
    importer = real if own else "packages/app"
    if not own:
        _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    if unknown:
        _ranged_settings(tmp_path, [".native", ""], scope="@s")
        config = {"extends": "@s/settings/base", "include": ["src"]}
    else:
        options = {"module": "CommonJS", "moduleResolution": "Node10"}
        config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, f"{importer}/tsconfig.json", json.dumps(config))
    use = f'import {{ f }} from "@x/{name}";\nexport {{ f }};\n'
    _write(tmp_path, f"{importer}/src/use.ts", use)
    changed = f"packages/{name}{'.native' if unknown else ''}.ts"
    if deletes:
        _write(tmp_path, changed, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / changed).unlink()
    else:
        _write(tmp_path, changed, "export const f = 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [changed]) if deletes else ([changed], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, [importer], paths=False)
    assert moved == (not own, frozenset({importer} if own else ()))
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, changed, "--base", base, importer, listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    ("entry", "link", "ends"),
    [
        ("../../../lib", "packages/lib/native.ts", ("../../ext/a.ts", "../../ext/b.ts")),
        ("../../../../links/lib", "links/lib", ("../vendor/lib", "../packages/lib")),
        ("../../../hop/../lib", "packages/hop", ("../vendor/sub", "hop2")),
        ("../../../../other/lib", "other", ("vendor", None)),
    ],
    ids=["in-the-package", "past-the-entry", "climbed-out-of", "on-the-way"],
)
def test_an_import_through_a_link_under_a_suffix_directory_moves_by_a_link_on_its_way(
    tmp_path: Path, entry: str, link: str, ends: tuple[str, str | None]
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and `node_modules/@x/lib` is a
    link to it. `app`'s `src/use.ts` imports it under Node10 and `["/native", ""]` through
    `app`'s `node_modules/@x/lib`, a link with the target `entry`, so through that link the
    compiler tries `native.ts` before the package's fields (tsc 5.9.3). The window
    retargets the link `link` from the first of `ends` to the second, or deletes it where a
    directory takes its place, so the import takes:

    - `ext/a.ts` at the base and `ext/b.ts` at the head through a link `native.ts` in the
      package;
    - `vendor/lib/native.ts` at the base and `index.ts` at the head through `links/lib`,
      which the entry leads to, or through `packages/hop`, which its target climbs out of
      (`hop/../lib`);
    - `vendor/lib/native.ts` at the base and `other/lib/index.ts` at the head through
      `other`, on the way to the directory the entry leads to in place of the package.

    Each moves the import."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    for rel in (
        "ext/a.ts",
        "ext/b.ts",
        "vendor/lib/native.ts",
        "vendor/sub/a.ts",
        "packages/hop2/a.ts",
    ):
        _write(tmp_path, rel, "export const f = 2;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {
        "module": "CommonJS",
        "moduleResolution": "Node10",
        "moduleSuffixes": ["/native", ""],
    }
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    use = 'import { f } from "@x/lib";\nexport { f };\n'
    _write(tmp_path, "packages/app/src/use.ts", use)
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    (tmp_path / "packages/app/node_modules/@x").mkdir(parents=True)
    (tmp_path / "packages/app/node_modules/@x/lib").symlink_to(entry)
    at, (before, after) = tmp_path / link, ends
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(before)
    base = _commit(tmp_path, "base")
    at.unlink()
    if after:
        at.symlink_to(after)
    else:
        _write(tmp_path, f"{link}/lib/index.ts", "export const f = 3;\n")
    _commit(tmp_path, "head")
    changed, deleted = ([link], []) if after else ([], [link])
    moved = _MOD.sources_moved_for(tmp_path, base, changed, deleted, ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--changed-file-list" if after else "--deleted-file-list"
    out = _run("has-config", tmp_path, link, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize("unknown", [False, True], ids=["node10", "suffixes-unknown"])
@pytest.mark.parametrize("holds", [False, True], ids=["no-entry", "other-entry"])
def test_an_import_reads_the_package_s_path_as_a_file_in_a_nearer_node_modules_without_it(
    tmp_path: Path, holds: bool, unknown: bool, deletes: bool
) -> None:
    """`node_modules/@x/lib` leads to `@x/lib` in `packages/lib`, which holds `index.ts`,
    and `packages/app/node_modules/@x` is a link to `vendor`, which holds no `lib`, or a
    `lib/` that is no package. `app`'s `src/use.ts` imports `@x/lib` under Node10, or under
    a config that extends `@s/settings/base`, under `[".native", ""]` the check cannot
    read. The compiler tries `@x/lib` as a file, the suffix and the extension after it as
    text, in each `node_modules` on its way up, whether that one leads the name to the
    package or not, so through the nearer link it tries `vendor/lib.ts`, or
    `vendor/lib.native.ts`, before the package's directory: the import takes that file at
    one end and `packages/lib/index.ts` at the other, where the window adds it or deletes
    it (tsc 5.9.3), which moves the import."""
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    (tmp_path / "packages/app/node_modules").mkdir(parents=True)
    (tmp_path / "packages/app/node_modules/@x").symlink_to("../../../vendor")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    if unknown:
        _ranged_settings(tmp_path, [".native", ""], scope="@s")
        config = {"extends": "@s/settings/base", "include": ["src"]}
    else:
        options = {"module": "CommonJS", "moduleResolution": "Node10"}
        config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, "vendor/lib/notes.txt" if holds else "vendor/notes.txt", "notes\n")
    changed = f"vendor/lib{'.native' if unknown else ''}.ts"
    if deletes:
        _write(tmp_path, changed, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / changed).unlink()
    else:
        _write(tmp_path, changed, "export const f = 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [changed]) if deletes else ([changed], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, changed, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("window", ["added", "deleted", "relinked"])
@pytest.mark.parametrize("own", [False, True], ids=["other", "own"])
@pytest.mark.parametrize(
    ("package", "file"),
    [
        ("lib", "lib.native.ts"),
        ("chart.js", "chart.native.ts"),
        ("chart.d.ts", "chart.native.ts"),
        ("lib.v2", "lib.d.v2.native.ts"),
    ],
    ids=["plain-name", "js-name", "declaration-name", "other-name"],
)
def test_an_import_through_a_scope_link_takes_a_module_beside_the_package_under_suffixes_unknown(
    tmp_path: Path, package: str, file: str, own: bool, window: str
) -> None:
    """`@x/<package>` lies in `packages/<package>` and holds `index.ts`, and
    `node_modules/@x` is a link to `packages`. `src/use.ts` of `app`, or of the package,
    imports it under a config that extends `@s/settings/base`, under `[".native", ""]` the
    check cannot read: through the scope's link the compiler tries the package's path as a
    file before its directory, `packages/lib.native.ts` beside `lib/`, so the import takes
    that file at one end and `index.ts` at the other, where the window adds it or deletes
    it, or takes `ext/a.ts` and `ext/b.ts` where the window retargets a link of that name
    from one to the other (tsc 5.9.3). It strips a known extension from the name first,
    `.js` from `chart.js` and `.d.ts` from `chart.d.ts`, and reads the text after another
    name's last dot as one, whose declaration it tries, `lib.d.v2.native.ts` for `lib.v2`,
    then joins the suffix to what is left as text. So under unknown suffixes a module or
    link whose path starts with the package's, less that extension, counts, and the window
    moves the import."""
    _ranged_settings(tmp_path, [".native", ""], scope="@s")
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    manifest = json.dumps({"name": f"@x/{package}"})
    _write(tmp_path, f"packages/{package}/package.json", manifest)
    _write(tmp_path, f"packages/{package}/index.ts", "export const f = 1;\n")
    importer = f"packages/{package}" if own else "packages/app"
    if not own:
        _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    config = {"extends": "@s/settings/base", "include": ["src"]}
    _write(tmp_path, f"{importer}/tsconfig.json", json.dumps(config))
    use = f'import {{ f }} from "@x/{package}";\nexport {{ f }};\n'
    _write(tmp_path, f"{importer}/src/use.ts", use)
    changed = f"packages/{file}"
    if window == "relinked":
        _write(tmp_path, "ext/a.ts", "export const f = 2;\n")
        _write(tmp_path, "ext/b.ts", "export const f = 3;\n")
        (tmp_path / changed).symlink_to("../ext/a.ts")
    elif window == "deleted":
        _write(tmp_path, changed, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if window == "relinked":
        (tmp_path / changed).unlink()
        (tmp_path / changed).symlink_to("../ext/b.ts")
    elif window == "deleted":
        (tmp_path / changed).unlink()
    else:
        _write(tmp_path, changed, "export const f = 2;\n")
    _commit(tmp_path, "head")
    deletes = window == "deleted"
    added, deleted = ([], [changed]) if deletes else ([changed], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, [importer], paths=False)
    assert moved == (not own, frozenset({importer} if own else ()))
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, changed, "--base", base, importer, listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    ("key", "added"),
    [
        ("./feature", "feature.ts"),
        ("./feature", "feature/index.ts"),
        ("./feature.js", "feature.js.ts"),
        ("./feature.js", "feature.js/index.ts"),
    ],
    ids=["file", "directory", "file-with-extension", "directory-with-extension"],
)
def test_a_subpath_import_through_a_link_reads_the_package_s_path_joined_with_it(
    tmp_path: Path, key: str, added: str
) -> None:
    """`@x/lib`, in `packages/lib`, exports `.` from `./index.js` and `key` from
    `./source/feature.js`, holds `index.ts` and `source/feature.ts`, and a
    `node_modules/@x/lib` leads to it. `app`'s config sets Node10, which reads no
    `exports`, and its `src/use.ts` imports the subpath `key` names through the link: the
    compiler tries the package's own path joined with the subpath as a file, then as a
    directory, so the import takes no file at the base and, at the head, the `added` the
    window adds in the package (tsc 5.9.3), which moves it."""
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    manifest = {"name": "@x/lib", "exports": {".": "./index.js", key: "./source/feature.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/source/feature.ts", "export const g = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    use = f'import {{ g }} from "@x/lib{key[1:]}";\nexport {{ g }};\n'
    _write(tmp_path, "packages/app/src/use.ts", use)
    base = _commit(tmp_path, "base")
    added = f"packages/lib/{added}"
    _write(tmp_path, added, "export const g = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    out = _run("has-config", tmp_path, added, "--base", base, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize(
    ("fields", "held", "added"),
    [
        ({}, True, "packages/lib.ts"),
        ({"main": "./main.js"}, True, "packages/lib/main.ts"),
        ({"types": "./types/api.d.ts"}, True, "packages/lib/types/api.d.ts"),
        ({}, False, "packages/lib/index.ts"),
    ],
    ids=["beside", "main", "types", "index"],
)
def test_a_bare_import_through_a_link_of_a_package_that_exports_subpaths_alone_reads_its_fields(
    tmp_path: Path, fields: dict[str, str], held: bool, added: str, rewrite: bool
) -> None:
    """`@x/lib`, in `packages/lib`, exports `./feature` from `./feature.js` and nothing for
    `.`, holds `feature.ts`, and `index.ts` or not, and `node_modules/@x` is a link to
    `packages`. `app`'s config sets Node10, which reads no `exports`, and its `src/use.ts`
    imports the bare `@x/lib` through the link: the compiler tries the package's path as a
    file, `packages/lib.ts`, then its `types` or `main`, then `index.ts`, and the rewrite,
    which maps `.` to no source, writes the alias of `./feature` alone. So the import takes
    `index.ts`, or no file, at the base and the `added` the window adds at the head, under
    the rewrite or without it (tsc 5.9.3), which moves it."""
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    manifest = {"name": "@x/lib", "exports": {"./feature": "./feature.js"}, **fields}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/feature.ts", "export const g = 1;\n")
    if held:
        _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, added, "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=rewrite)
    assert moved == (True, frozenset())
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added, "--base", base, *paths, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize(
    ("entry", "link", "ends", "moves"),
    [
        (None, "packages/lib", ("../versions/v1", "../versions/v2"), True),
        ("../../links/lib", "links/lib", ("../versions/v1", "../versions/v2"), True),
        (None, "packages/lib", ("../versions/v1", "../versions/v3"), True),
        (None, "packages/lib", ("../versions/v1", None), True),
        ("../../links/lib", "links/lib", ("../versions/v1", None), True),
        (None, "docs/current", ("../versions/v1", "../versions/v2"), False),
        (None, "versions/v1/notes.md", ("../../docs/a.md", "../../docs/b.md"), False),
    ],
    ids=[
        "in-the-scope",
        "past-the-entry",
        "to-no-package",
        "deleted",
        "deleted-past-the-entry",
        "elsewhere",
        "in-the-package",
    ],
)
def test_an_import_through_a_link_moves_by_a_link_on_the_way_to_the_package(
    tmp_path: Path,
    entry: str | None,
    link: str,
    ends: tuple[str, str | None],
    moves: bool,
    rewrite: bool,
) -> None:
    """`versions/v1` and `versions/v2` each hold an `index.ts` and a `package.json` that
    names `@x/lib`, at 1.0.0 and 2.0.0, and `versions/v3` an `index.ts` alone. `app`'s
    `src/use.ts` imports `@x/lib` under Node10 through `node_modules/@x/lib`: through
    `node_modules/@x`, a link to `packages`, where `packages/lib` is a link to `v1`, or
    through a link `node_modules/@x/lib` to `links/lib`, a link to `v1`. The window
    retargets the link `link` from the first of `ends` to the second, or deletes it, and
    changes no file of either version. Where that link lies on the import's way the import
    takes `v1/index.ts` at the base and `v2/index.ts`, `v3/index.ts` or no file at the
    head, under the rewrite, which writes no alias of a package with no entry, or without
    it (tsc 5.9.3), which moves it; a link no entry passes, `docs/current`, or one in the
    package past the files the compiler reads there, moves nothing."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    for version in ("1", "2"):
        manifest = {"name": "@x/lib", "version": f"{version}.0.0"}
        _write(tmp_path, f"versions/v{version}/package.json", json.dumps(manifest))
        _write(tmp_path, f"versions/v{version}/index.ts", f"export const v{version} = 1;\n")
    _write(tmp_path, "versions/v3/index.ts", "export const v3 = 1;\n")
    for name in ("a", "b"):
        _write(tmp_path, f"docs/{name}.md", f"{name}\n")
    if entry:
        (tmp_path / "node_modules/@x").mkdir(parents=True)
        (tmp_path / "node_modules/@x/lib").symlink_to(entry)
    else:
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules/@x").symlink_to("../packages")
    (before, after), at = ends, tmp_path / link
    # the link on the import's way, which the window may retarget
    on_the_way = tmp_path / ("links/lib" if entry else "packages/lib")
    for path, to in {on_the_way: "../versions/v1", at: before}.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(to)
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    base = _commit(tmp_path, "base")
    at.unlink()
    if after:
        at.symlink_to(after)
    _commit(tmp_path, "head")
    changed, deleted = ([link], []) if after else ([], [link])
    moved = _MOD.sources_moved_for(
        tmp_path, base, changed, deleted, ["packages/app"], paths=rewrite
    )
    assert moved == (moves, frozenset())
    paths = ["--workspace-paths"] if rewrite else []
    listed_as = "--changed-file-list" if after else "--deleted-file-list"
    out = _run(
        "has-config", tmp_path, link, "--base", base, *paths, "packages/app", listed_as=listed_as
    )
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize(
    ("link", "before", "after", "importer"),
    [
        ("src/node_modules", "../../../vendor/nm", None, "src"),
        ("src/node_modules", None, "../../../vendor/nm", "src"),
        ("src/node_modules", "../../../vendor/nm", "../../../vendor/nm2", "src"),
        ("src/node_modules/@x/lib", "../../../../../versions/v2", None, "src"),
        ("src/deep/node_modules/@x/lib", "../../../../../../versions/v2", None, "src/deep"),
        ("src/node_modules/@x", "../../../../vendor/nm/@x", None, "src"),
    ],
    ids=["deleted", "added", "retargeted", "in-a-node-modules", "deeper", "scope-link"],
)
def test_an_import_moves_by_a_tracked_node_modules_link_below_a_member_s_directory(
    tmp_path: Path, link: str, before: str | None, after: str | None, importer: str, rewrite: bool
) -> None:
    """`versions/v1` and `versions/v2` each hold an `index.ts` and a `package.json` that
    names `@x/lib`. `node_modules/@x` is a link to `packages`, where `packages/lib` is a
    link to `v1`, and `vendor/nm/@x/lib` a link to `v2`, `vendor/nm2/@x/lib` one to `v1`.
    A source of `web` in `importer` imports `@x/lib` under Node10, and the link `link` in
    `apps/web` git tracks: `src/node_modules` itself, as `.gitignore`'s `node_modules/`
    ignores directories alone, leading to `vendor/nm` or `vendor/nm2`; or, where
    `.gitignore` names the root's `/node_modules/` alone, `@x/lib` in `src/node_modules`
    or `src/deep/node_modules`, leading to `v2`, or `@x` in `src/node_modules`, leading to
    `vendor/nm/@x`. The window deletes, adds or retargets that link, and git takes away
    each directory a deletion empties, so the import takes `v2/index.ts` at one end and
    `v1/index.ts` at the other (tsc 5.9.3), which moves it, though the head holds no
    `node_modules` there where the window deletes it."""
    named = link.endswith("/node_modules")
    _write(tmp_path, ".gitignore", "node_modules/\n" if named else "/node_modules/\n")
    for version in ("1", "2"):
        manifest = {"name": "@x/lib", "version": f"{version}.0.0"}
        _write(tmp_path, f"versions/v{version}/package.json", json.dumps(manifest))
        _write(tmp_path, f"versions/v{version}/index.ts", f"export const v{version} = 1;\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages/lib").symlink_to("../versions/v1")
    for vendor, version in (("nm", "v2"), ("nm2", "v1")):
        (tmp_path / f"vendor/{vendor}/@x").mkdir(parents=True)
        (tmp_path / f"vendor/{vendor}/@x/lib").symlink_to(f"../../../versions/{version}")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    use = 'import * as lib from "@x/lib";\nexport { lib };\n'
    _write(tmp_path, f"apps/web/{importer}/use.ts", use)
    at = tmp_path / "apps/web" / link
    if before:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(before)
    base = _commit(tmp_path, "base")
    if before:
        at.unlink()
        # as a checkout of the head holds none, the directories the deletion empties go
        for up in at.parents:
            if up == tmp_path / "apps/web/src" or any(up.iterdir()):
                break
            up.rmdir()
    if after:
        at.symlink_to(after)
    _commit(tmp_path, "head")
    rel = f"apps/web/{link}"
    changed, deleted = ([rel], []) if after else ([], [rel])
    moved = _MOD.sources_moved_for(tmp_path, base, changed, deleted, ["apps/web"], paths=rewrite)
    assert moved == (True, frozenset())
    paths = ["--workspace-paths"] if rewrite else []
    listed_as = "--changed-file-list" if after else "--deleted-file-list"
    out = _run("has-config", tmp_path, rel, "--base", base, *paths, "apps/web", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize(
    ("files", "moves"),
    [
        (["@x/lib/index.ts"], True),
        (["@x/lib/package.json", "@x/lib/index.ts"], True),
        (["@x/lib.ts"], True),
        (["@x/other/index.ts"], False),
    ],
    ids=["index", "with-its-manifest", "as-a-file", "another-name"],
)
def test_an_import_moves_by_a_copy_of_a_package_in_a_tracked_node_modules(
    tmp_path: Path, files: list[str], moves: bool, deletes: bool, rewrite: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and `node_modules/@x` is a
    link to `packages`; `.gitignore` names the root's `/node_modules/` alone, so git
    tracks `apps/web/src/node_modules`. `web`'s `src/use.ts` imports `@x/lib` under
    Node10, and the window adds or deletes `files` there: a copy of `@x/lib`, with its
    `package.json` or with none, or `@x/lib.ts`, which the compiler tries as a file
    first. The import takes the copy at one end and `packages/lib/index.ts` at the other
    (tsc 5.9.3), which moves it; a copy of a package by a name no package of the
    checkout has, as a dependency the checkout commits, moves nothing here."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const v = 1;\n")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    _write(tmp_path, "apps/web/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    copied = [f"apps/web/src/node_modules/{name}" for name in files]

    def copy() -> None:
        for path in copied:
            text = (
                json.dumps({"name": "@x/lib"})
                if path.endswith(".json")
                else "export const v = 9;\n"
            )
            _write(tmp_path, path, text)

    if deletes:
        copy()
    base = _commit(tmp_path, "base")
    if deletes:
        shutil.rmtree(tmp_path / "apps/web/src/node_modules")
    else:
        copy()
    _commit(tmp_path, "head")
    changed, gone = ([], copied) if deletes else (copied, [])
    moved = _MOD.sources_moved_for(tmp_path, base, changed, gone, ["apps/web"], paths=rewrite)
    assert moved == (moves, frozenset())
    window = ["--base", base, *(["--workspace-paths"] if rewrite else [])]
    for flag, listed in (("--changed-file-list", changed), ("--deleted-file-list", gone)):
        at = tmp_path / ".git" / flag.strip("-")  # where no later commit takes it
        at.write_bytes(b"".join(os.fsencode(path) + b"\0" for path in listed))
        window += [flag, str(at)]
    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "has-config", "--checkout", str(tmp_path)]
        + [*window, "apps/web"],
        capture_output=True,
    )
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize(
    ("name", "copy", "suffixes", "importer", "moves"),
    [
        ("@x/chart.js", "@x/chart.ts", None, "src", True),
        ("@x/lib.v2", "@x/lib.d.v2.ts", None, "src", True),
        ("@x/lib", "@x/lib-native.ts", ["-native", ""], "src", True),
        ("lib", "lib/index.ts", None, "src", True),
        ("lib", "b/node_modules/lib/index.ts", None, "src/node_modules/b", True),
        ("@x/lib", "@types/x__lib/index.d.ts", None, "src", True),
        ("lib", "@types/lib/index.d.ts", None, "src", True),
        ("@x/.hidden", "@x/.d.hidden.ts", None, "src", True),
        ("@x/lib", "@y/lib.ts", None, "src", False),
        ("@x/lib", "@x/li.ts", None, "src", False),
        ("@x/lib", "@types/lib/index.d.ts", None, "src", False),
    ],
    ids=[
        "js-name",
        "other-name",
        "suffix",
        "unscoped",
        "two-levels",
        "types",
        "unscoped-types",
        "a-dot-name",
        "another-scope",
        "a-shorter-name",
        "types-unmangled",
    ],
)
def test_an_import_moves_by_a_copy_of_a_package_s_own_path_in_a_tracked_node_modules(
    tmp_path: Path,
    name: str,
    copy: str,
    suffixes: list[str] | None,
    importer: str,
    moves: bool,
    deletes: bool,
    rewrite: bool,
) -> None:
    """`name` lies in `packages/<its last part>` and holds `index.ts`, and the root's
    `node_modules` leads to it; `.gitignore` names the root's `/node_modules/` alone, so
    git tracks `apps/web/src/node_modules`, which holds `copy`, and the importing
    `b/use.ts` for `two-levels`. A source of `web` in `importer`, under Node10 and
    `suffixes`, imports `name`: the compiler tries the package's own path as a file, less
    its extension, `chart` for `chart.js` and `lib` for `lib.v2`, with a suffix and an
    extension after it, so it takes `@x/chart.ts`, `@x/lib.d.v2.ts` or `@x/lib-native.ts`
    in the nearer `node_modules`, the copy `lib/index.ts` there or in a `node_modules`
    below it, the types `@types/x__lib` for `@x/lib` and `@types/lib` for `lib`, or
    `@x/.d.hidden.ts` for `@x/.hidden`, whose name less its extension is empty. The window
    adds or deletes the copy, and git the directories a deletion empties, so the import
    takes it at one end and `packages/.../index.ts` at the other (tsc 5.9.3), which moves
    it; `@y/lib.ts`, `@x/li.ts` and `@types/lib` for `@x/lib` it takes at neither end,
    which moves nothing."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    group, _, leaf = name.rpartition("/")
    (tmp_path / "node_modules").mkdir()
    if group:
        (tmp_path / "node_modules" / group).symlink_to("../packages")
    else:
        (tmp_path / "node_modules" / leaf).symlink_to(f"../packages/{leaf}")
    _write(tmp_path, f"packages/{leaf}/package.json", json.dumps({"name": name}))
    _write(tmp_path, f"packages/{leaf}/index.ts", "export const v = 1;\n")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options: dict[str, Any] = {"module": "CommonJS", "moduleResolution": "Node10"}
    options |= {"moduleSuffixes": suffixes} if suffixes else {}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    use = f'import * as lib from "{name}";\nexport {{ lib }};\n'
    _write(tmp_path, f"apps/web/{importer}/use.ts", use)
    if importer != "src":
        _write(tmp_path, "apps/web/src/main.ts", 'export * from "./node_modules/b/use";\n')
    at = tmp_path / "apps/web/src/node_modules" / copy
    rel = str(at.relative_to(tmp_path))
    if deletes:
        _write(tmp_path, rel, "export const v = 9;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        at.unlink()
        for up in at.parents:  # as a checkout of the head holds none, the emptied ones go
            if any(up.iterdir()):
                break
            up.rmdir()
    else:
        _write(tmp_path, rel, "export const v = 9;\n")
    _commit(tmp_path, "head")
    changed, gone = ([], [rel]) if deletes else ([rel], [])
    moved = _MOD.sources_moved_for(tmp_path, base, changed, gone, ["apps/web"], paths=rewrite)
    assert moved == (moves, frozenset())
    paths = ["--workspace-paths"] if rewrite else []
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, rel, "--base", base, *paths, "apps/web", listed_as=listed_as)
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize(
    ("link", "target", "copy", "moves"),
    [
        ("node_modules/@x", "../../../vendor", "vendor/lib/index.ts", True),
        ("node_modules", "../../vendor/nm", "vendor/nm/@x/lib/index.ts", True),
        ("node_modules/@x/lib", "../../../../vendor/lib", "vendor/lib/index.ts", True),
        ("node_modules/@types", "../../../vendor/types", "vendor/types/x__lib/index.d.ts", True),
        ("node_modules/@types", "../../../vendor/types", "vendor/types/x__lib.d.ts", True),
        ("node_modules", "../../vendor/nm", "vendor/nm/@types/x__lib.d.ts", True),
        ("src/node_modules", "../../../vendor/nm", "vendor/nm/@x/lib/index.ts", True),
        ("src/node_modules", "../../../vendor/nm", "vendor/nm/@x/lib.ts", True),
        ("node_modules/@x", "../../../vendor", "vendor/other/index.ts", False),
        ("node_modules/@x", "../../../vendor", "packages/lib/notes.ts", False),
    ],
    ids=[
        "scope-link",
        "node-modules-link",
        "entry-link",
        "types-link",
        "types-link-file",
        "node-modules-link-types-file",
        "nested-link",
        "nested-link-file",
        "another-name",
        "in-the-package",
    ],
)
def test_an_import_moves_by_a_copy_of_a_package_behind_a_nearer_node_modules_link(
    tmp_path: Path, link: str, target: str, copy: str, moves: bool, deletes: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`; `.gitignore` names `node_modules`, so git
    tracks none. `app`'s `src/use.ts` imports `@x/lib` under Node10, and `app`'s `link`
    leads to `target`: its `node_modules/@x` to `vendor`, its `node_modules` or
    `src/node_modules` to `vendor/nm`, its `node_modules/@x/lib` to `vendor/lib`, or its
    `node_modules/@types` to `vendor/types`. The window adds or deletes `copy`, and git
    the directories a deletion empties, so the link leads nowhere at one end: the
    compiler takes `vendor/lib/index.ts`, `vendor/nm/@x/lib/index.ts`,
    `vendor/nm/@x/lib.ts`, `vendor/types/x__lib/index.d.ts`, `vendor/types/x__lib.d.ts`
    or `vendor/nm/@types/x__lib.d.ts` through the nearer link at the other and
    `packages/lib/index.ts` at the first (tsc 5.9.3), which moves the import;
    `vendor/other/index.ts`, at a name no package has, and `packages/lib/notes.ts`, in
    the package the root's link leads the name to, it takes at neither end, which moves
    nothing."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    at = tmp_path / "packages/app" / link
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(target)
    if deletes:
        _write(tmp_path, copy, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / copy).unlink()
        for up in (tmp_path / copy).parents:  # as a checkout of the head holds none
            if any(up.iterdir()):
                break
            up.rmdir()
    else:
        _write(tmp_path, copy, "export const f = 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [copy]) if deletes else ([copy], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved == (moves, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, copy, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
def test_an_import_moves_by_a_file_beside_a_name_a_tracked_link_leads_away_from_the_package(
    tmp_path: Path, deletes: bool
) -> None:
    """`@x/lib` lies in `packages/lib`, and no `node_modules` link leads to it;
    `.gitignore` names the root's `/node_modules/` alone, so git tracks the link
    `apps/node_modules/@x` to `vendor`, where `lib/index.ts` lies. `web`'s `src/use.ts`
    imports `@x/lib` under Node10, and the window adds or deletes `vendor/lib.ts`, which
    the compiler tries before the directory: the import takes `vendor/lib.ts` at one end
    and `vendor/lib/index.ts` at the other (tsc 5.9.3), which moves it."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    _write(tmp_path, "apps/web/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    (tmp_path / "apps/node_modules").mkdir(parents=True)
    (tmp_path / "apps/node_modules/@x").symlink_to("../../vendor")
    _write(tmp_path, "vendor/lib/index.ts", "export const f = 2;\n")
    beside = "vendor/lib.ts"
    if deletes:
        _write(tmp_path, beside, "export const f = 3;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / beside).unlink()
    else:
        _write(tmp_path, beside, "export const f = 3;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [beside]) if deletes else ([beside], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["apps/web"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("filter", tmp_path, beside, "--base", base, "--", "apps/web", listed_as=listed_as)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["apps/web"]


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize("tracked", [False, True], ids=["behind-a-scope-link", "tracked-copy"])
def test_an_import_moves_by_a_file_a_link_in_a_copy_of_a_package_leads_to(
    tmp_path: Path, tracked: bool, deletes: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`. A nearer copy of `@x/lib` holds the link
    `index.ts` to `shared/x.ts`: `vendor/lib`, where `app`'s `node_modules/@x` is a link
    to `vendor`, or `app`'s own `node_modules/@x/lib`, which git tracks where
    `.gitignore` names the root's `/node_modules/` alone. `app`'s `src/use.ts` imports
    `@x/lib` under Node10, and the window adds or deletes `shared/x.ts`: the import takes
    it through the link at one end and `packages/lib/index.ts` at the other, where the
    link leads nowhere (tsc 5.9.3), which moves it."""
    _write(tmp_path, ".gitignore", "/node_modules/\n" if tracked else "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    if tracked:
        at = tmp_path / "packages/app/node_modules/@x/lib/index.ts"
    else:
        (tmp_path / "packages/app/node_modules").mkdir(parents=True)
        (tmp_path / "packages/app/node_modules/@x").symlink_to("../../../vendor")
        at = tmp_path / "vendor/lib/index.ts"
    at.parent.mkdir(parents=True)
    at.symlink_to(os.path.relpath(tmp_path / "shared/x.ts", at.parent))
    _write(tmp_path, "shared/notes.txt", "notes\n")
    shared = "shared/x.ts"
    if deletes:
        _write(tmp_path, shared, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / shared).unlink()
    else:
        _write(tmp_path, shared, "export const f = 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [shared]) if deletes else ([shared], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, shared, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    ("copy", "moves"),
    [("@x/lib", True), ("@types/x__lib", True), ("@x/other", False)],
    ids=["copy", "types", "another-name"],
)
def test_an_import_moves_by_the_manifest_of_a_copy_of_a_package_in_a_tracked_node_modules(
    tmp_path: Path, copy: str, moves: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`; `.gitignore` names the root's
    `/node_modules/` alone, so git tracks `apps/node_modules/<copy>`, which holds a
    `package.json` whose `types` names `a.d.ts`, and `a.d.ts` and `b.d.ts`. `web`'s
    `src/use.ts` imports `@x/lib` under Node10, and the window switches only that `types`
    to `b.d.ts`: the compiler takes the copy's `a.d.ts` at the base and its `b.d.ts` at
    the head, for `@x/lib` or for its types `@types/x__lib` (tsc 5.9.3), which moves the
    import and selects `web`; a copy at a name no package of the checkout has moves
    nothing here, as an add or a delete there does not."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const v = 1;\n")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    _write(tmp_path, "apps/web/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    manifest = f"apps/node_modules/{copy}/package.json"
    _write(tmp_path, manifest, json.dumps({"name": copy, "types": "a.d.ts"}))
    _write(tmp_path, f"apps/node_modules/{copy}/a.d.ts", "export declare const a: 1;\n")
    _write(tmp_path, f"apps/node_modules/{copy}/b.d.ts", "export declare const b: 2;\n")
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps({"name": copy, "types": "b.d.ts"}))
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [manifest], [], ["apps/web"], paths=False)
    assert moved == (moves, frozenset())
    out = _run("filter", tmp_path, manifest, "--base", base, "--", "apps/web")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == (["apps/web"] if moves else [])


@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "named"])
@pytest.mark.parametrize("linked", [False, True], ids=["manifest", "linked-manifest"])
@pytest.mark.parametrize(
    "copy",
    [".vendor/lib", "vendor/lib", "packages/node_modules/@x/lib"],
    ids=["behind-a-link-to-a-dot-directory", "behind-a-link", "tracked"],
)
def test_a_member_s_import_moves_by_the_manifest_of_a_nearer_copy_wherever_it_lies(
    tmp_path: Path, copy: str, linked: bool, named: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`. A nearer copy of `@x/lib`, at `copy`,
    holds a `package.json` whose `types` names `a.d.ts`, beside `a.d.ts` and `b.d.ts`,
    and that names `@x/lib` or nothing: `.vendor/lib` or `vendor/lib`, where `app`'s
    `node_modules/@x` is a link to the directory above it, or
    `packages/node_modules/@x/lib`, which git tracks where `.gitignore` names the root's
    `/node_modules/` alone. The `package.json` is the file itself, or a link to
    `shared/lib.json`. `app`'s `src/use.ts` imports `@x/lib` under
    Node10, and the window switches only that `types` to `b.d.ts`, in the manifest or in
    the file it leads to: the compiler takes the copy's `a.d.ts` at the base and its
    `b.d.ts` at the head (tsc 5.9.3), which moves the import and selects `app`, which
    holds none of those files."""
    tracked = "node_modules" in copy
    _write(tmp_path, ".gitignore", "/node_modules/\n" if tracked else "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    if not tracked:
        (tmp_path / "packages/app/node_modules").mkdir(parents=True)
        (tmp_path / "packages/app/node_modules/@x").symlink_to(f"../../../{copy.split('/')[0]}")
    manifest = tmp_path / copy / "package.json"
    edited = tmp_path / "shared/lib.json" if linked else manifest
    _write(tmp_path, f"{copy}/a.d.ts", "export declare const f: 1;\n")
    _write(tmp_path, f"{copy}/b.d.ts", "export declare const f: 2;\n")
    name = {"name": "@x/lib"} if named else {}
    _write(tmp_path, str(edited.relative_to(tmp_path)), json.dumps({**name, "types": "a.d.ts"}))
    if linked:
        manifest.symlink_to(os.path.relpath(edited, manifest.parent))
    base = _commit(tmp_path, "base")
    edited.write_text(json.dumps({**name, "types": "b.d.ts"}))
    _commit(tmp_path, "head")
    rel = str(edited.relative_to(tmp_path))
    out = _run("filter", tmp_path, rel, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/app"]
    out = _run("has-config", tmp_path, rel, "--base", base, "packages/app")
    assert out.returncode == 0, out.stderr


def test_a_file_in_a_package_whose_name_begins_with_another_s_moves_no_import_of_either(
    tmp_path: Path,
) -> None:
    """pnpm links `@x/ui-kit`, in `packages/ui-kit`, into `app`'s `node_modules/@x`, and
    no `@x/ui` there, though `@x/ui` lies in `packages/ui`. `app`'s `src/use.ts` imports
    `@x/ui-kit` under Node10, which takes its `index.ts`; the window adds
    `packages/ui-kit/src/extra.ts`, which no import takes. `ui-kit` begins with `ui`, but
    its own entry leads to its package, whose files the check reads by its entries, so
    the window moves nothing (tsc 5.9.3)."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    for name in ("ui", "ui-kit"):
        _write(tmp_path, f"packages/{name}/package.json", json.dumps({"name": f"@x/{name}"}))
        _write(tmp_path, f"packages/{name}/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/ui-kit";\nexport { f };\n')
    (tmp_path / "packages/app/node_modules/@x").mkdir(parents=True)
    (tmp_path / "packages/app/node_modules/@x/ui-kit").symlink_to("../../../ui-kit")
    base = _commit(tmp_path, "base")
    added = "packages/ui-kit/src/extra.ts"
    _write(tmp_path, added, "export const g = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved == (False, frozenset())


def test_an_import_moves_by_the_manifest_of_a_package_in_a_dot_directory(tmp_path: Path) -> None:
    """`@x/lib` lies in `.packages/lib`, a dot-directory the walk of the package scopes
    does not go into, and the root's `node_modules/@x/lib` is a link to it; its
    `package.json` names `@x/lib`, and its `types` `a.d.ts`, beside `a.d.ts` and `b.d.ts`.
    `app`'s `src/use.ts` imports `@x/lib` under Node10, and the window switches only that
    `types` to `b.d.ts`: the compiler takes `.packages/lib/a.d.ts` at the base and
    `.packages/lib/b.d.ts` at the head (tsc 5.9.3), which moves the import and selects
    `app`, as the entry `node_modules/@x/lib` the check reads leads into that directory,
    where `exports_moved` reads no dot-directory's manifest."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../.packages/lib")
    manifest = ".packages/lib/package.json"
    _write(tmp_path, manifest, json.dumps({"name": "@x/lib", "types": "a.d.ts"}))
    _write(tmp_path, ".packages/lib/a.d.ts", "export declare const f: 1;\n")
    _write(tmp_path, ".packages/lib/b.d.ts", "export declare const f: 2;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps({"name": "@x/lib", "types": "b.d.ts"}))
    _commit(tmp_path, "head")
    assert _MOD.exports_moved(tmp_path, base, [manifest]) is False
    moved = _MOD.sources_moved_for(tmp_path, base, [manifest], [], ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    out = _run("filter", tmp_path, manifest, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/app"]


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize(
    ("copy", "field", "target", "moves"),
    [
        (
            "apps/node_modules/@x/lib",
            {"types": "../../../../shared/lib.d.ts"},
            "shared/lib.d.ts",
            True,
        ),
        (
            "apps/node_modules/@x/lib",
            {"typesVersions": {"*": {"*": ["../../../../types/*"]}}},
            "types/index.d.ts",
            True,
        ),
        ("vendor/lib", {"types": "../../../../shared/lib.d.ts"}, "apps/shared/lib.d.ts", True),
        ("libs/lib", {"types": "../shared/lib.d.ts"}, "vendor/shared/lib.d.ts", True),
        ("apps/node_modules/@x/lib", {"types": "../../../../lib.d.ts"}, "lib.d.ts", True),
        ("vendor/lib", {"types": "../../shared/lib.d.ts"}, "shared/lib.d.ts", False),
        (
            "apps/node_modules/@x/lib",
            {"types": "../../../../shared/lib.d.ts"},
            "shared/other.d.ts",
            False,
        ),
    ],
    ids=[
        "tracked-copy",
        "tracked-copy-types-versions",
        "copy-behind-a-scope-link",
        "package-behind-an-entry-link",
        "tracked-copy-to-the-root",
        "elsewhere-behind-a-scope-link",
        "beside-the-target",
    ],
)
def test_an_import_moves_by_a_file_a_copy_s_manifest_names_outside_it(
    tmp_path: Path,
    copy: str,
    field: dict[str, Any],
    target: str,
    moves: bool,
    deletes: bool,
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`; `web`'s `src/use.ts` imports `@x/lib` under
    Node10. A nearer copy of it, with an `index.d.ts`, has a `package.json` whose `field`
    climbs out of it: `apps/node_modules/@x/lib`, which git tracks where `.gitignore` names
    the root's `/node_modules/` alone, or `vendor/lib`, where `apps/web/node_modules/@x`
    is a link to `vendor`; or the package itself lies in `libs/lib`, which
    `apps/web/node_modules/@x/lib` is a link to, beside the link
    `apps/web/node_modules/@x/shared` to `vendor/shared`. The compiler joins the field to
    the path it reads the copy at, not to its real path, so it takes `target`, which the
    window adds or deletes, at one end and the copy's `index.d.ts`, or the package's
    `index.ts`, at the other (tsc 5.9.3), which moves the import; through
    `apps/web/node_modules/@x/lib`, `vendor/lib`'s `../../shared/lib.d.ts` names
    `apps/web/node_modules/shared/lib.d.ts`, so `shared/lib.d.ts` moves nothing, and
    neither does `shared/other.d.ts` beside the `shared/lib.d.ts` a target names; a target
    at the checkout's root, `lib.d.ts`, counts as one in any directory does."""
    tracked = copy.startswith("apps/node_modules")
    _write(tmp_path, ".gitignore", "/node_modules/\n" if tracked else "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    _write(tmp_path, "apps/web/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    named = copy == "libs/lib"
    if named:
        (tmp_path / "packages/lib/package.json").unlink()
        (tmp_path / "packages/lib/index.ts").unlink()
        _write(tmp_path, "libs/lib/index.ts", "export const f = 1;\n")
    else:
        _write(tmp_path, f"{copy}/index.d.ts", "export declare const a: 1;\n")
    _write(
        tmp_path,
        f"{copy}/package.json",
        json.dumps({**field, **({"name": "@x/lib"} if named else {})}),
    )
    if not tracked:
        (tmp_path / "apps/web/node_modules/@x").mkdir(parents=True)
    if copy == "vendor/lib":
        (tmp_path / "apps/web/node_modules/@x").rmdir()
        (tmp_path / "apps/web/node_modules/@x").symlink_to("../../../vendor")
    elif named:
        (tmp_path / "apps/web/node_modules/@x/lib").symlink_to("../../../../libs/lib")
        (tmp_path / "apps/web/node_modules/@x/shared").symlink_to("../../../../vendor/shared")
    for keep in ("shared", "types", "vendor", "apps/shared"):
        _write(tmp_path, f"{keep}/notes.txt", "notes\n")
    if deletes:
        _write(tmp_path, target, "export declare const b: 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / target).unlink()
    else:
        _write(tmp_path, target, "export declare const b: 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [target]) if deletes else ([target], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["apps/web"], paths=False)
    assert moved.aliased is moves
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("filter", tmp_path, target, "--base", base, "--", "apps/web", listed_as=listed_as)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == (["apps/web"] if moves else [])


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
@pytest.mark.parametrize(
    ("source", "importer"),
    [
        ("shared/appsrc", "shared/appsrc"),
        (".shared/appsrc", ".shared/appsrc"),
        ("shared/appsrc", "other/inner"),
    ],
    ids=["plain", "in-a-dot-directory", "through-a-link-in-the-target"],
)
def test_an_import_moves_by_a_copy_behind_a_node_modules_link_below_a_linked_source_directory(
    tmp_path: Path, source: str, importer: str, deletes: bool
) -> None:
    """`@x/lib` lies in `packages/lib` and holds `index.ts`, and the root's
    `node_modules/@x` is a link to `packages`. `app`'s `src` is a link to `source`,
    `shared/appsrc` or `.shared/appsrc` in a dot-directory, or `shared/appsrc` whose
    `inner` is a link to `other/inner` in turn. The `use.ts` in `importer` imports `@x/lib`
    under Node10, and the `node_modules/@x` there, which git ignores, is a link to
    `vendor`. The window adds or deletes `vendor/lib/index.ts`: the compiler reads
    `use.ts` by the links' path and finds the nearer link there, so it takes
    `vendor/lib/index.ts` at one end and `packages/lib/index.ts` at the other (tsc 5.9.3),
    which moves the import, though the walk of the package scopes, which follows no link,
    finds that `node_modules` in `importer` alone."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, f"{importer}/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, f"{source}/index.ts", "export const z = 1;\n")
    (tmp_path / "packages/app/src").symlink_to(f"../../{source}")
    if importer != source:
        (tmp_path / source / "inner").symlink_to(f"../../{importer}")
    (tmp_path / importer / "node_modules").mkdir()
    (tmp_path / importer / "node_modules/@x").symlink_to("../../../vendor")
    _write(tmp_path, "vendor/notes.txt", "notes\n")
    copy = "vendor/lib/index.ts"
    if deletes:
        _write(tmp_path, copy, "export const f = 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / copy).unlink()
        (tmp_path / copy).parent.rmdir()
    else:
        _write(tmp_path, copy, "export const f = 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [copy]) if deletes else ([copy], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    listed_as = "--deleted-file-list" if deletes else "--changed-file-list"
    out = _run("has-config", tmp_path, copy, "--base", base, "packages/app", listed_as=listed_as)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("deletes", [False, True], ids=["added", "deleted"])
def test_a_copy_below_a_linked_source_directory_joins_its_fields_to_the_link_s_path(
    tmp_path: Path, deletes: bool
) -> None:
    """`@x/lib` lies in `packages/lib`, and `app`'s `src` is a link to `shared/appsrc`,
    whose `use.ts` imports `@x/lib` under Node10; `.gitignore` names the root's
    `/node_modules/` alone, so git tracks the copy `shared/appsrc/node_modules/@x/lib`,
    whose `types` is `../../../../../t/lib.d.ts`, beside its `index.d.ts`. The compiler
    reads the copy at `packages/app/src/node_modules/@x/lib`, by the link's path, and
    joins the field to that, so it takes `packages/t/lib.d.ts`, which the window adds or
    deletes, at one end and the copy's `index.d.ts` at the other (tsc 5.9.3), which moves
    the import; joined to the copy's real path the field would name `t/lib.d.ts`."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "shared/appsrc/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    (tmp_path / "packages/app/src").symlink_to("../../shared/appsrc")
    manifest = json.dumps({"types": "../../../../../t/lib.d.ts"})
    _write(tmp_path, "shared/appsrc/node_modules/@x/lib/package.json", manifest)
    _write(tmp_path, "shared/appsrc/node_modules/@x/lib/index.d.ts", "export declare const a: 1;\n")
    for keep in ("packages/t", "t"):
        _write(tmp_path, f"{keep}/notes.txt", "notes\n")
    target = "packages/t/lib.d.ts"
    if deletes:
        _write(tmp_path, target, "export declare const b: 2;\n")
    base = _commit(tmp_path, "base")
    if deletes:
        (tmp_path / target).unlink()
    else:
        _write(tmp_path, target, "export declare const b: 2;\n")
    _commit(tmp_path, "head")
    added, deleted = ([], [target]) if deletes else ([target], [])
    moved = _MOD.sources_moved_for(tmp_path, base, added, deleted, ["packages/app"], paths=False)
    assert moved.aliased is True


def _climbing_scope_links(root: Path, count: int) -> None:
    """`count` packages `@x/p<i>` in `packages/p<i>`, each a member whose `types` climbs
    out of it to `../../dist/p<i>/index.d.ts`, and whose `node_modules/@x` is a link to
    `packages`, as is the root's."""
    _write(root, ".gitignore", "node_modules\n")
    (root / "node_modules").mkdir()
    (root / "node_modules/@x").symlink_to("../packages")
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    for i in range(count):
        manifest = {"name": f"@x/p{i}", "types": f"../../dist/p{i}/index.d.ts"}
        _write(root, f"packages/p{i}/package.json", json.dumps(manifest))
        _write(root, f"packages/p{i}/tsconfig.json", json.dumps({"compilerOptions": options}))
        _write(root, f"packages/p{i}/src/index.ts", "export const v = 1;\n")
        (root / f"packages/p{i}/node_modules").mkdir()
        (root / f"packages/p{i}/node_modules/@x").symlink_to("../../../packages")


def test_the_copy_check_reads_each_climbing_target_once_a_window_not_once_an_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of 20 members' `node_modules/@x` leads to all 20 packages, and each package's
    `types` climbs out of it: the 400 entries read that target through 400 paths, which
    all stay in a `node_modules`, so the check reads the real paths of the 20 packages'
    targets and of the 20 `node_modules`, not one for each entry, and a window of 300
    added files asks of each scope directory those 20 links share once a path."""
    count = 20
    _climbing_scope_links(tmp_path, count)
    base = _commit(tmp_path, "base")
    added = [f"packages/p0/src/f{i}.ts" for i in range(300)]
    for path in added:
        _write(tmp_path, path, "export const w = 1;\n")
    _commit(tmp_path, "head")
    calls = {"realpath": 0, "unread": 0}
    realpath, led_on = os.path.realpath, _MOD._Links._led_on
    behind_a_link, unread = _MOD._Links._behind_a_link, _MOD._Links._unread
    reading: list[str] = []

    def counted_realpath(path: Any, **kwargs: Any) -> str:
        calls["realpath"] += "led_on" in reading
        return realpath(path, **kwargs)

    def counted_led_on(self: Any, *args: Any) -> bool:
        reading.append("led_on")
        try:
            return led_on(self, *args)
        finally:
            reading.pop()

    def counted_behind_a_link(self: Any, *args: Any) -> bool:
        reading.append("behind_a_link")
        try:
            return behind_a_link(self, *args)
        finally:
            reading.pop()

    def counted_unread(self: Any, *args: Any) -> bool:
        calls["unread"] += "behind_a_link" in reading
        return unread(self, *args)

    monkeypatch.setattr(os.path, "realpath", counted_realpath)
    monkeypatch.setattr(_MOD._Links, "_led_on", counted_led_on)
    monkeypatch.setattr(_MOD._Links, "_behind_a_link", counted_behind_a_link)
    monkeypatch.setattr(_MOD._Links, "_unread", counted_unread)
    members = [f"packages/p{i}" for i in range(count)]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], members, paths=False)
    assert moved == (False, frozenset())
    assert calls["realpath"] <= 3 * count
    assert calls["unread"] <= 2 * len(added)


@pytest.mark.parametrize(
    "target", ["../\u0000/x.d.ts", "/\ud800/x.d.ts"], ids=["nul", "lone-surrogate"]
)
def test_a_manifest_target_no_file_system_path_spells_fails_no_window(
    tmp_path: Path, target: str
) -> None:
    """`@x/lib`'s `types` is `target`, which holds a NUL, or a lone surrogate the file
    system's encoding cannot spell, so it names no file the system can hold: a window that
    adds a source of `app`, which `node_modules/@x` linked to `packages` leads `@x/lib` to,
    reads the field and moves nothing by it."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    manifest = {"name": "@x/lib", "types": target}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = "packages/app/src/new.ts"
    _write(tmp_path, added, "export const g = 1;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved == (False, frozenset())
    out = _run("filter", tmp_path, added, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr


def test_an_include_entry_no_file_system_path_spells_fails_no_window(tmp_path: Path) -> None:
    """`app`'s config includes `../\\ud800/*.ts` beside `src`, a lone surrogate the file
    system's encoding cannot spell, so the entry names no directory: a window that adds a
    source of `app` selects `app` and moves no import."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src", "../\ud800/*.ts"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = "packages/app/src/new.ts"
    _write(tmp_path, added, "export const g = 1;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved == (False, frozenset())
    out = _run("filter", tmp_path, added, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/app"]
    out = _run("has-config", tmp_path, added, "--base", base, "packages/app")
    assert out.returncode == 1, out.stderr


_NODE_NEXT_WEB = {
    "compilerOptions": {"module": "NodeNext", "moduleResolution": "NodeNext"},
    "include": ["src"],
}


@pytest.mark.parametrize("field", ["imports", "type"])
def test_a_member_s_import_moves_by_a_package_s_imports_or_type_alone(
    tmp_path: Path, field: str
) -> None:
    """`@x/lib` lies in `packages/lib`, which `node_modules/@x` links to, and `web`'s
    `src/use.ts` imports it under NodeNext, from a file of module format. Its `index.d.ts`
    re-exports `#impl`, which its `imports` maps to `a.d.ts`, or its `index.ts` imports
    `dep`, whose `exports` sends `import` to `esm.d.ts` and `require` to `cjs.d.ts`, from a
    package of `type` `commonjs`. The window switches only `imports` to `b.d.ts`, or
    `type` to `module`: the compiler takes `b.d.ts` for `#impl`, or `esm.d.ts` for `dep`,
    at the head and the other at the base (tsc 5.9.3), so `web`'s program moves though
    none of its files does, and the filter selects it, as a link it reads leads to
    `@x/lib`."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    if field == "imports":
        lib = {"name": "@x/lib", "type": "module", "types": "./index.d.ts"}
        before, after = (
            {**lib, "imports": {"#impl": "./a.d.ts"}},
            {**lib, "imports": {"#impl": "./b.d.ts"}},
        )
        _write(tmp_path, "packages/lib/index.d.ts", 'export * from "#impl";\n')
        _write(tmp_path, "packages/lib/a.d.ts", "export declare const a: 1;\n")
        _write(tmp_path, "packages/lib/b.d.ts", "export declare const a: 2;\n")
        use = 'import { a } from "@x/lib";\nexport { a };\n'
    else:
        lib = {"name": "@x/lib", "types": "./index.ts"}
        before, after = {**lib, "type": "commonjs"}, {**lib, "type": "module"}
        dep = {"name": "dep", "exports": {".": {"import": "./esm.d.ts", "require": "./cjs.d.ts"}}}
        _write(tmp_path, "node_modules/dep/package.json", json.dumps(dep))
        _write(tmp_path, "node_modules/dep/esm.d.ts", "export declare const v: 1;\n")
        _write(tmp_path, "node_modules/dep/cjs.d.ts", "export declare const v: 2;\n")
        _write(tmp_path, "packages/lib/index.ts", 'import { v } from "dep";\nexport { v };\n')
        use = 'import { v } from "@x/lib";\nexport { v };\n'
    manifest = "packages/lib/package.json"
    _write(tmp_path, manifest, json.dumps(before))
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web", "type": "module"}))
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(_NODE_NEXT_WEB))
    _write(tmp_path, "apps/web/src/use.ts", use)
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps(after))
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [manifest], [], ["apps/web"], paths=False)
    assert moved.aliased is True
    out = _run("filter", tmp_path, manifest, "--base", base, "--", "apps/web")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["apps/web"]


@pytest.mark.parametrize(
    ("manifest", "after", "ignore", "selects"),
    [
        (
            "packages/lib/node_modules/left-pad/package.json",
            {"version": "1.1.0"},
            "/node_modules/",
            True,
        ),
        ("packages/lib/.fixtures/demo/package.json", {"version": "1.1.0"}, "node_modules", True),
        (
            ".github/actions/x/node_modules/core/package.json",
            {"version": "3.2.0"},
            "/node_modules/",
            True,
        ),
        (".github/actions/x/package.json", {"main": "b.js"}, "/node_modules/", False),
        ("packages/lib/package.json", {"version": "1.1.0"}, "/node_modules/", True),
        ("packages/lib/package.json", {"description": "lib"}, "/node_modules/", False),
    ],
    ids=[
        "dependency-in-a-package",
        "fixture-in-a-package",
        "action-dependency",
        "action-manifest",
        "package-version",
        "package-description",
    ],
)
def test_a_manifest_in_a_node_modules_or_dot_directory_counts_by_any_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: str,
    after: dict[str, str],
    ignore: str,
    selects: bool,
) -> None:
    """`web` and `core`, the latter unscoped, are members, and `node_modules/@x` links to
    `packages`, where `@x/lib` lies. The window changes only `manifest`. One in a
    `node_modules` or a dot-directory counts by any field, as a copy's `version` and
    `peerDependencies` merge two copies, so a tracked dependency's or a dot-directory
    fixture's `version` in `@x/lib`, which the root's link leads into, and a dependency's
    `version` in a GitHub action's `node_modules`, at the name `core` begins with, select
    every member, which rebuilds more than the compiler needs. The action's own manifest,
    which no entry leads to, selects none. A plain manifest's `version`, by which the
    compiler merges `@x/lib` with another copy of its name, selects every member too, as
    the root's link leads to it, and its `description`, which neither `exports_moved` nor
    the fields its files resolve by or its package id read, moves no field: that window
    reads no link at all."""
    _write(tmp_path, ".gitignore", f"{ignore}\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    for name, pkg in (("web", "@x/web"), ("core", "core")):
        _write(tmp_path, f"packages/{name}/package.json", json.dumps({"name": pkg}))
        _write(tmp_path, f"packages/{name}/tsconfig.json", json.dumps({"compilerOptions": options}))
        _write(
            tmp_path,
            f"packages/{name}/src/index.ts",
            'import { f } from "@x/lib";\nexport { f };\n',
        )
    _write(tmp_path, ".github/actions/x/package.json", json.dumps({"name": "x-action"}))
    before = {"name": Path(manifest).parent.name, "version": "1.0.0", "main": "a.js"}
    if manifest == "packages/lib/package.json":
        before["name"] = "@x/lib"
    _write(tmp_path, manifest, json.dumps(before))
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps({**before, **after}))
    _commit(tmp_path, "head")
    members = ["packages/web", "packages/core"]
    with monkeypatch.context() as patch:
        if "description" in after:  # no field the check reads moves: it ends before the link walk
            patch.setattr(_MOD, "_Links", None)
        moved = _MOD.sources_moved_for(tmp_path, base, [manifest], [], members, paths=False)
    assert moved == (selects, frozenset())
    out = _run("filter", tmp_path, manifest, "--base", base, "--", *members)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == (members if selects else [])


def test_tree_at_reads_each_link_and_the_whole_name_of_each_file_asked(tmp_path: Path) -> None:
    """The base's tree (`_tree_at`): each link, `lnk`, comes back by its name, and each
    asked regular file by the record whose whole name it is, so `na` is not taken from
    `x\\tna`, `\\tna` or ` \\tna`, whose names end with a tab and it; an asked link reads
    the regular files too."""
    _write(tmp_path, "na", "b\n")
    _write(tmp_path, "x\tna", "a\n")
    _write(tmp_path, "\tna", "c\n")
    _write(tmp_path, " \tna", "d\n")
    (tmp_path / "lnk").symlink_to("na")
    base = _commit(tmp_path, "base")
    blob = {
        name: _git(tmp_path, "rev-parse", f"{base}:{name}").strip().encode()
        for name in ("na", "x\tna", "lnk")
    }
    tree = _MOD._tree_at(tmp_path, base, {"na", "missing"})
    assert tree.links == {"lnk": blob["lnk"]}
    assert tree.asked == {blob["na"]: ["na"]}
    assert tree.files == frozenset()
    tree = _MOD._tree_at(tmp_path, base, {"x\tna", "lnk"})
    assert tree.asked == {blob["x\tna"]: ["x\tna"]}
    assert tree.files == {"na", "x\tna", "\tna", " \tna"}


def _commit_link(root: Path, name: bytes, target: str) -> str:
    """Commit a link at `name` to `target` in the index alone, with none on disk: a file
    system may refuse a name that is no UTF-8 (APFS does). Returns the commit."""

    def git(*args: str, stdin: bytes) -> bytes:
        argv = ["git", "-C", str(root), *args]
        return subprocess.run(argv, input=stdin, check=True, capture_output=True).stdout

    blob = git("hash-object", "-w", "--stdin", stdin=target.encode()).strip()
    git("update-index", "-z", "--index-info", stdin=b"120000 " + blob + b"\t" + name + b"\0")
    _git(root, "commit", "-qm", "link")
    return _git(root, "rev-parse", "HEAD").strip()


def test_followed_at_reads_a_name_by_its_bytes_and_none_a_nul_cuts(tmp_path: Path) -> None:
    """git's batch input reads a name up to a NUL, so `x\\0y.json` would read the blob of
    `x`: it is unread. A name that is no UTF-8, as `os.fsdecode` gives `pk\\xff`, is read by
    its bytes, through the link it is to the file it leads to."""
    _write(tmp_path, "x", "{}\n")
    _write(tmp_path, "shared/p.json", json.dumps({"name": "odd"}))
    _commit(tmp_path, "files")
    base = _commit_link(tmp_path, b"pk\xff/package.json", "../shared/p.json")
    name = os.fsdecode(b"pk\xff/package.json")
    found, unread = _MOD._followed_at(tmp_path, base, ["x\0y.json", name])
    assert unread == {"x\0y.json"}
    blob = _git(tmp_path, "rev-parse", f"{base}:shared/p.json").strip()
    assert found == {name: blob.encode()}


def _copies_of_lib(root: Path) -> None:
    """`@x/lib` in `packages/lib`, which the root's `node_modules/@x` links to, with an
    `index.d.ts`; `.gitignore` names the root's `/node_modules/` alone, so git tracks
    `apps/node_modules`; `web` in `apps/web`."""
    _write(root, ".gitignore", "/node_modules/\n")
    (root / "node_modules").mkdir()
    (root / "node_modules/@x").symlink_to("../packages")
    lib = {"name": "@x/lib", "types": "./index.d.ts"}
    _write(root, "packages/lib/package.json", json.dumps(lib))
    _write(
        root, "packages/lib/index.d.ts", "export declare const a: 0;\nexport declare const v: 0;\n"
    )


@pytest.mark.parametrize(
    "case",
    ["types-imports", "types-type", "dependency-s-own-copy", "version"],
)
def test_a_member_s_import_moves_by_a_tracked_copy_s_manifest_alone(
    tmp_path: Path, case: str
) -> None:
    """`web` imports `@x/lib`, or `thirdparty`, and git tracks `apps/node_modules`, where
    the window changes only a copy's `package.json`:

    - `types-imports`: the types copy `@types/x__lib`, whose `index.d.ts` re-exports
      `#impl`, maps it from `./a.d.ts` to `./b.d.ts` (`imports`), under NodeNext;
    - `types-type`: that copy's `index.d.ts` re-exports `dep`, whose `exports` sends
      `import` to `esm.d.ts` and `require` to `cjs.d.ts`, and its `type` goes from
      `commonjs` to `module`, under NodeNext;
    - `dependency-s-own-copy`: `thirdparty`'s `index.d.ts` re-exports `@x/lib`, which its
      own tracked `node_modules/@x/lib` holds, whose `types` goes from `a.d.ts` to
      `b.d.ts`, under Node10;
    - `version`: `web` imports `@x/lib` and `thirdparty`, which re-exports it; the copies
      `apps/node_modules/@x/lib` and `thirdparty`'s `node_modules/@x/lib` are both
      `1.0.0`, so the compiler merges them, and the window bumps the nearer to `1.0.1`,
      which brings the other's `other.d.ts` into the program, under Node10.

    The compiler takes another file at each end (tsc 5.9.3), which moves the import and
    selects `web`."""
    _copies_of_lib(tmp_path)
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web", "type": "module"}))
    nodenext = case.startswith("types")
    config = _NODE_NEXT_WEB
    if not nodenext:
        options = {"module": "CommonJS", "moduleResolution": "Node10"}
        config = {"compilerOptions": options, "include": ["src"]}
        _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    _write(tmp_path, "apps/web/tsconfig.json", json.dumps(config))
    types = "apps/node_modules/@types/x__lib"
    nested = "apps/node_modules/thirdparty/node_modules/@x/lib"
    third = {"name": "thirdparty", "types": "index.d.ts"}
    if case == "types-imports":
        base = {"name": "@types/x__lib", "type": "module", "types": "index.d.ts"}
        before, after = (
            {**base, "imports": {"#impl": "./a.d.ts"}},
            {**base, "imports": {"#impl": "./b.d.ts"}},
        )
        _write(tmp_path, f"{types}/index.d.ts", 'export * from "#impl";\n')
        _write(tmp_path, f"{types}/a.d.ts", "export declare const a: 1;\n")
        _write(tmp_path, f"{types}/b.d.ts", "export declare const a: 2;\n")
        use, manifest = 'import { a } from "@x/lib";\nexport { a };\n', f"{types}/package.json"
    elif case == "types-type":
        base = {"name": "@types/x__lib", "types": "index.d.ts"}
        before, after = {**base, "type": "commonjs"}, {**base, "type": "module"}
        _write(tmp_path, f"{types}/index.d.ts", 'export * from "dep";\n')
        dep = {"name": "dep", "exports": {".": {"import": "./esm.d.ts", "require": "./cjs.d.ts"}}}
        _write(tmp_path, "apps/node_modules/dep/package.json", json.dumps(dep))
        _write(tmp_path, "apps/node_modules/dep/esm.d.ts", "export declare const v: 1;\n")
        _write(tmp_path, "apps/node_modules/dep/cjs.d.ts", "export declare const v: 2;\n")
        use, manifest = 'import { v } from "@x/lib";\nexport { v };\n', f"{types}/package.json"
    elif case == "dependency-s-own-copy":
        _write(tmp_path, "apps/node_modules/thirdparty/package.json", json.dumps(third))
        _write(tmp_path, "apps/node_modules/thirdparty/index.d.ts", 'export * from "@x/lib";\n')
        base = {"name": "@x/lib", "version": "1.0.0"}
        before, after = {**base, "types": "a.d.ts"}, {**base, "types": "b.d.ts"}
        _write(tmp_path, f"{nested}/a.d.ts", "export declare const a: 1;\n")
        _write(tmp_path, f"{nested}/b.d.ts", "export declare const a: 2;\n")
        use, manifest = 'import { a } from "thirdparty";\nexport { a };\n', f"{nested}/package.json"
    else:
        base = {"name": "@x/lib", "types": "index.d.ts"}
        before, after = {**base, "version": "1.0.0"}, {**base, "version": "1.0.1"}
        _write(
            tmp_path,
            "apps/node_modules/@x/lib/index.d.ts",
            "export declare const a: 1;\nexport declare const g: 1;\n",
        )
        _write(tmp_path, "apps/node_modules/thirdparty/package.json", json.dumps(third))
        _write(tmp_path, "apps/node_modules/thirdparty/index.d.ts", 'export { g } from "@x/lib";\n')
        _write(tmp_path, f"{nested}/package.json", json.dumps({**base, "version": "1.0.0"}))
        _write(tmp_path, f"{nested}/index.d.ts", 'export * from "./other";\n')
        _write(tmp_path, f"{nested}/other.d.ts", "export declare const g: 2;\n")
        use = 'import { a } from "@x/lib";\nimport { g } from "thirdparty";\nexport { a, g };\n'
        manifest = "apps/node_modules/@x/lib/package.json"
    _write(tmp_path, "apps/web/src/use.ts", use)
    _write(tmp_path, manifest, json.dumps(before))
    base_commit = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps(after))
    _commit(tmp_path, "head")
    out = _run("filter", tmp_path, manifest, "--base", base_commit, "--", "apps/web")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["apps/web"]


@pytest.mark.parametrize("entry", ["types", "pattern", "aliased"])
def test_a_member_s_import_moves_by_the_version_of_a_package_a_workspace_link_leads_to(
    tmp_path: Path, entry: str
) -> None:
    """`web` imports `@x/lib`, which the root's `node_modules/@x` links to `packages`, and
    `thirdparty`, which re-exports `g` from its own tracked copy of `@x/lib`. Both are
    `1.0.0`, so the compiler merges them, and the window bumps `packages/lib` to `1.0.1`
    alone: the copy's `other.d.ts` then enters the program (tsc 5.9.3 `--listFiles`), so
    the bump moves the import, and the filter selects `web`, under Node10. So it does
    under the workspace rewrite where the import resolves through the link: by `types`
    where the rewrite writes no alias, or by a subpath of a pattern export
    (`@x/lib/index` by `./*`), which it never aliases. Where it aliases the bare name to
    the package's source (`aliased`, in a pnpm workspace), every importer, `thirdparty`
    too, takes that file, no copy is read, and the bump moves nothing."""
    _copies_of_lib(tmp_path)
    lib: dict[str, Any] = {"name": "@x/lib", "types": "./index.d.ts", "version": "1.0.0"}
    spec = "@x/lib"
    if entry == "pattern":
        lib = {"name": "@x/lib", "exports": {"./*": "./*.d.ts"}, "version": "1.0.0"}
        spec = "@x/lib/index"
    elif entry == "aliased":
        lib["exports"] = {".": "./dist/index.js"}
        _write(tmp_path, "pnpm-workspace.yaml", 'packages:\n  - "packages/*"\n  - "apps/*"\n')
        _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"include": ["src"]}))
        _write(tmp_path, "packages/lib/src/index.ts", "export const a = 1;\nexport const g = 1;\n")
    _write(
        tmp_path,
        "packages/lib/index.d.ts",
        "export declare const a: 1;\nexport declare const g: 1;\n",
    )
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    _write(tmp_path, "apps/web/package.json", json.dumps({"name": "web"}))
    _write(
        tmp_path,
        "apps/web/tsconfig.json",
        json.dumps({"compilerOptions": options, "include": ["src"]}),
    )
    third = {"name": "thirdparty", "types": "index.d.ts"}
    nested = "apps/node_modules/thirdparty/node_modules/@x/lib"
    _write(tmp_path, "apps/node_modules/thirdparty/package.json", json.dumps(third))
    _write(tmp_path, "apps/node_modules/thirdparty/index.d.ts", f'export {{ g }} from "{spec}";\n')
    _write(tmp_path, f"{nested}/package.json", json.dumps(lib))
    _write(tmp_path, f"{nested}/index.d.ts", 'export * from "./other";\n')
    _write(tmp_path, f"{nested}/other.d.ts", "export declare const g: 2;\n")
    use = f'import {{ a }} from "{spec}";\nimport {{ g }} from "thirdparty";\nexport {{ a, g }};\n'
    _write(tmp_path, "apps/web/src/use.ts", use)
    manifest = "packages/lib/package.json"
    _write(tmp_path, manifest, json.dumps(lib))
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps({**lib, "version": "1.0.1"}))
    _commit(tmp_path, "head")
    out = _run("filter", tmp_path, manifest, "--base", base, "--", "apps/web")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["apps/web"]
    for paths, moved in ((False, True), (True, entry != "aliased")):
        found = _MOD.sources_moved_for(tmp_path, base, [manifest], [], ["apps/web"], paths=paths)
        assert found == (moved, frozenset())


def test_a_climbing_target_holding_a_lone_surrogate_names_the_path_node_writes(
    tmp_path: Path,
) -> None:
    """`@x/lib`'s `types` is `../\\ud800/x.d.ts`, and the root's `node_modules/@x` links to
    `packages`: Node writes the lone surrogate as U+FFFD, so the compiler takes
    `packages/\ufffd/x.d.ts` for `app`'s import once the window adds it (tsc 5.9.3), which
    moves the import and selects `app`."""
    _write(tmp_path, ".gitignore", "/node_modules/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    manifest = {"name": "@x/lib", "types": "../\ud800/x.d.ts"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/index.d.ts", "export declare const f: 0;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = "packages/\ufffd/x.d.ts"
    _write(tmp_path, added, "export declare const f: 1;\n")
    _commit(tmp_path, "head")
    out = _run("filter", tmp_path, added, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/app"]
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved.aliased is True


@pytest.mark.parametrize(
    "name", ["./\ud800", "./\u0000", "@x/./\ud800"], ids=["surrogate", "nul", "scoped"]
)
def test_a_package_name_no_path_spells_fails_no_window(tmp_path: Path, name: str) -> None:
    """A workspace package's name holds a lone surrogate or a NUL past a `.` part, which
    no `node_modules` entry can spell: a window that adds a source of `app` selects `app`
    and fails nothing."""
    _write(tmp_path, "packages/odd/package.json", json.dumps({"name": name}))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", "export const f = 1;\n")
    base = _commit(tmp_path, "base")
    added = "packages/app/src/new.ts"
    _write(tmp_path, added, "export const g = 1;\n")
    _commit(tmp_path, "head")
    out = _run("filter", tmp_path, added, "--base", base, "--", "packages/app")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == ["packages/app"]


def test_a_manifest_link_of_a_name_that_is_no_utf_8_fails_no_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """`pk\\xff/package.json`, a directory name that is no UTF-8, is a tracked link to
    `shared/p.json`, and the window moves only that file's `main`: the check reads the
    link's name by its bytes, as git holds it, through the link at the base, so it selects
    every member by the moved field rather than fail, and reads the base tree once for the
    window. Only the index holds the link (`_commit_link`): the working tree's walk and read
    of it are answered here with the file it leads to."""
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", "export const f = 1;\n")
    _write(tmp_path, "shared/p.json", json.dumps({"name": "odd", "main": "a.js"}))
    _commit(tmp_path, "files")
    base = _commit_link(tmp_path, b"pk\xff/package.json", "../shared/p.json")
    _write(tmp_path, "shared/p.json", json.dumps({"name": "odd", "main": "b.js"}))
    _git(tmp_path, "commit", "-qm", "head", "shared/p.json")
    raw = os.fsdecode(b"pk\xff/package.json")
    read_bytes, reported_names = Path.read_bytes, _MOD._reported_names

    def read(path: Path) -> bytes:
        return read_bytes(tmp_path / "shared/p.json" if path == tmp_path / raw else path)

    def names(path: Path, *args: Any) -> set[str]:
        return {raw, "shared/p.json"} if path == tmp_path / raw else reported_names(path, *args)

    listings: list[str] = []
    git_out = _MOD._git_out

    def counted(checkout: Path, *args: str, **kwargs: Any) -> bytes:
        if args[0] == "ls-tree":
            listings.append(args[0])
        return git_out(checkout, *args, **kwargs)

    monkeypatch.setattr(_MOD, "_git_out", counted)
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(_MOD, "_reported_names", names)
    listed = tmp_path / "changed.txt"
    listed.write_bytes(b"shared/p.json\0")
    argv = ["filter", "--checkout", str(tmp_path), "--changed-file-list", str(listed)]
    assert _MOD.main([*argv, "--base", base, "--", "packages/app"]) == 0
    assert capsysbinary.readouterr().out == b"packages/app\0"
    assert _MOD.exports_moved(tmp_path, base, [raw]) is True
    manifests = [raw, "packages/app/package.json"]
    _MOD.sources_moved_for(tmp_path, base, manifests, [], ["packages/app"], paths=False)
    assert len(listings) == 1
    assert _MOD.exports_moved(tmp_path, "HEAD", [raw]) is False


def test_a_manifest_in_a_dot_directory_no_entry_leads_into_selects_no_member(
    tmp_path: Path,
) -> None:
    """`.github/actions/x/package.json` names a package no `node_modules` the members read
    leads to, and the window changes only its `main`: no member's import can reach it, so
    the filter selects none, where a manifest in a plain directory would select every
    member by that field (`exports_moved`)."""
    _write(tmp_path, ".gitignore", "node_modules\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    for name in ("app", "other"):
        _write(tmp_path, f"packages/{name}/package.json", json.dumps({"name": f"@x/{name}"}))
        _write(tmp_path, f"packages/{name}/tsconfig.json", json.dumps({"compilerOptions": options}))
        _write(tmp_path, f"packages/{name}/src/use.ts", "export const z = 1;\n")
    manifest = ".github/actions/x/package.json"
    _write(tmp_path, manifest, json.dumps({"name": "x", "main": "dist/index.js"}))
    base = _commit(tmp_path, "base")
    _write(tmp_path, manifest, json.dumps({"name": "x", "main": "dist/main.js"}))
    _commit(tmp_path, "head")
    out = _run("filter", tmp_path, manifest, "--base", base, "--", "packages/app", "packages/other")
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == []


@pytest.mark.parametrize("rewrite", [False, True], ids=["compiler", "rewrite"])
@pytest.mark.parametrize(
    ("manifest", "link", "ends", "moves"),
    [
        (True, "docs/current.md", ("../../../docs/a.md", "../../../docs/b.md"), False),
        (False, "index.ts", ("../../src/a.ts", "../../src/b.ts"), True),
    ],
    ids=["in-the-package", "in-a-directory-of-no-package"],
)
def test_a_link_changed_in_a_directory_an_import_through_a_scope_link_reaches(
    tmp_path: Path,
    manifest: bool,
    link: str,
    ends: tuple[str, str],
    moves: bool,
    rewrite: bool,
) -> None:
    """`node_modules/@x` is a link to `packages`, and `packages/lib` a directory that holds
    a `package.json` naming `@x/lib` and an `index.ts`, or neither, while `versions/v1`
    holds `@x/lib`. `app`'s `src/use.ts` imports `@x/lib` under Node10, and the window
    retargets the link `link` in `packages/lib` from the first of `ends` to the second.
    `docs/current.md` in the package is past what the compiler reads through the entry,
    so the import takes `index.ts` at both ends and nothing moves; in a directory that
    holds no package the compiler takes the `index.ts` link, so the import takes
    `src/a.ts` at the base and `src/b.ts` at the head (tsc 5.9.3), which moves it."""
    _write(tmp_path, ".gitignore", "node_modules/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/@x").symlink_to("../packages")
    if manifest:
        _write(tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib"}))
        _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    else:
        _write(tmp_path, "versions/v1/package.json", json.dumps({"name": "@x/lib"}))
        _write(tmp_path, "versions/v1/index.ts", "export const v1 = 1;\n")
    for name in ("docs/a.md", "docs/b.md", "src/a.ts", "src/b.ts"):
        _write(tmp_path, name, "export const f = 2;\n")
    (before, after), at = ends, tmp_path / "packages/lib" / link
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(before)
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10"}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/src/use.ts", 'import * as lib from "@x/lib";\nexport { lib };\n')
    base = _commit(tmp_path, "base")
    at.unlink()
    at.symlink_to(after)
    _commit(tmp_path, "head")
    changed = [f"packages/lib/{link}"]
    moved = _MOD.sources_moved_for(tmp_path, base, changed, [], ["packages/app"], paths=rewrite)
    assert moved == (moves, frozenset())
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, changed[0], "--base", base, *paths, "packages/app")
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("arbitrary", [False, True], ids=["plain", "arbitrary-extensions"])
@pytest.mark.parametrize(
    ("key", "added"),
    [
        ("./styles.css", "styles.d.css.ts"),
        ("./data.json", "data.d.json.ts"),
        ("./data.json", "data.json"),
    ],
    ids=["css-declaration", "json-declaration", "json"],
)
def test_a_subpath_import_of_another_extension_through_a_link_reads_the_path_joined_with_it(
    tmp_path: Path, key: str, added: str, arbitrary: bool
) -> None:
    """`@x/lib`, in `packages/lib`, exports `.` from `./index.js` and `key`, a subpath of
    an extension neither TypeScript's nor JavaScript's, from the same name below `./dist`,
    and a `node_modules/@x/lib` leads to it. `app`'s config sets Node10, which reads no
    `exports`, and `resolveJsonModule`, and `allowArbitraryExtensions` or not, and its
    `src/use.ts` imports the subpath through the link: the compiler tries the package's
    own path joined with the subpath, its declaration `styles.d.css.ts` for
    `./styles.css` among them and the file itself for `./data.json`, so the import takes
    no file at the base and the `added` the window adds in the package at the head (tsc
    5.9.3, which reports the declaration without `allowArbitraryExtensions`), which moves
    it."""
    (tmp_path / "node_modules/@x").mkdir(parents=True)
    (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    _write(tmp_path, ".gitignore", "node_modules/\n")
    manifest = {"name": "@x/lib", "exports": {".": "./index.js", key: f"./dist{key[1:]}"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    options = {"module": "CommonJS", "moduleResolution": "Node10", "resolveJsonModule": True}
    options |= {"allowArbitraryExtensions": True} if arbitrary else {}
    config = {"compilerOptions": options, "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    use = f'import x from "@x/lib{key[1:]}";\nexport {{ x }};\n'
    _write(tmp_path, "packages/app/src/use.ts", use)
    base = _commit(tmp_path, "base")
    added = f"packages/lib/{added}"
    declared = "declare const x: string;\nexport default x;\n"
    _write(tmp_path, added, '{"a": 1}\n' if added.endswith(".json") else declared)
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, [added], [], ["packages/app"], paths=False)
    assert moved == (True, frozenset())
    out = _run("has-config", tmp_path, added, "--base", base, "packages/app")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize(
    "link",
    ["", "node_modules", "packages/lib/test/node_modules"],
    ids=["unlinked", "hoisted-link", "nested-link"],
)
@pytest.mark.parametrize(
    "scope",
    [{"type": "module"}, {"name": "@x/lib-test", "devDependencies": {"@x/lib": "workspace:*"}}],
    ids=["no-name", "named"],
)
@pytest.mark.parametrize("resolution", ["NodeNext", "Node10"])
def test_a_source_under_a_nested_package_json_imports_its_package_through_a_link_back(
    tmp_path: Path, rewrite: bool, link: str, scope: dict[str, Any], resolution: str
) -> None:
    """`@x/lib`'s `test/t.ts` imports `@x/lib`, and `test/package.json`, which names no
    package or another one, is the nearest scope above it, so the compiler reads no own
    name there and resolves the import through a `node_modules/@x/lib` that leads back to
    `lib` (tsc 5.9.3), hoisted to the checkout's root or in `test`'s own directory, as
    pnpm installs a nested workspace package: by its `exports` under NodeNext, by its
    `main` under Node10. `lib`'s config sets `[".native", ""]`, so adding
    `src/index.native.ts` moves `lib`'s import, with the rewrite or without it; with no
    link the compiler resolves none."""
    manifest = {"name": "@x/lib", "exports": {".": "./src/index.js"}, "main": "./src/index.js"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/lib/test/package.json", json.dumps(scope))
    module = "NodeNext" if resolution == "NodeNext" else "CommonJS"
    options = {"module": module, "moduleResolution": resolution}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/test/t.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    if link:
        _write(tmp_path, ".gitignore", "node_modules/\n")
        (tmp_path / link / "@x").mkdir(parents=True)
        to = os.path.relpath(tmp_path / "packages/lib", tmp_path / link / "@x")
        (tmp_path / link / "@x/lib").symlink_to(to)
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = ["packages/lib/src/index.native.ts"]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/lib"], paths=rewrite)
    assert moved == (False, frozenset({"packages/lib"} if link else ()))
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added[0], "--base", base, *paths, "packages/lib")
    assert out.returncode == (0 if link else 1), out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("nested_link", [False, True], ids=["unlinked", "nested-link"])
@pytest.mark.parametrize(
    "scope",
    [None, "// a scope\n", "{'type': 'module'}\n"],
    ids=["no-package-json", "comment-only", "single-quoted"],
)
@pytest.mark.parametrize(
    ("resolution", "exports"),
    [("Node10", True), ("NodeNext", False), ("NodeNext", True)],
    ids=["node10", "nodenext-no-exports", "nodenext"],
)
def test_a_link_back_in_any_node_modules_inside_a_package_counts_for_its_own_name(
    tmp_path: Path,
    rewrite: bool,
    nested_link: bool,
    scope: str | None,
    resolution: str,
    exports: bool,
) -> None:
    """`@x/lib`'s `test/t.ts` imports `@x/lib`, and `test/node_modules/@x/lib` leads back to
    `lib`, or nothing does. `test` holds no `package.json`, or one the compiler reads as
    `{}`, a scope with no name (`readJson`: a comment alone, or single quotes). The compiler
    resolves the import from `test`'s own directory up, so through that link under Node10,
    and under NodeNext where the nearest scope reads no own name (tsc 5.9.3): adding
    `src/index.native.ts` under `[".native", ""]` moves it, with the rewrite or without
    it. With no link it moves only where `lib`'s own `exports` resolve it, under NodeNext
    with `test` in `lib`'s scope."""
    manifest: dict[str, Any] = {"name": "@x/lib", "main": "./src/index.js"}
    if exports:
        manifest["exports"] = {".": "./src/index.js"}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    if scope is not None:
        _write(tmp_path, "packages/lib/test/package.json", scope)
    module = "NodeNext" if resolution == "NodeNext" else "CommonJS"
    options = {"module": module, "moduleResolution": resolution}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/test/t.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    _write(tmp_path, ".gitignore", "node_modules/\n")
    if nested_link:
        (tmp_path / "packages/lib/test/node_modules/@x").mkdir(parents=True)
        (tmp_path / "packages/lib/test/node_modules/@x/lib").symlink_to("../../..")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    moves = nested_link or (resolution == "NodeNext" and exports and scope is None)
    added = ["packages/lib/src/index.native.ts"]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/lib"], paths=rewrite)
    assert moved == (False, frozenset({"packages/lib"} if moves else ()))
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added[0], "--base", base, *paths, "packages/lib")
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("extends", ["@repo/tsconfig/base.json", "./base.json"])
def test_an_import_by_a_package_s_own_name_under_unknown_suffixes_takes_names_of_its_entries(
    tmp_path: Path, extends: str
) -> None:
    """`@x/lib`'s config extends a config the check cannot read, a package's that no
    `node_modules` holds, as in a checkout not installed, or one that does not parse, so
    its resolution and suffixes are unknown. `src/use.ts` imports `@x/lib`, whose export
    `./src/index.js` the compiler can take under any suffix between the name and its
    extension: adding `src/index.native.ts` moves the import, and adding `src/feature.ts`,
    whose name no entry's begins it, does not."""
    _write(tmp_path, "packages/lib/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, "packages/lib/base.json", "{not json")
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"extends": extends}))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    for name, moves in (("feature.ts", False), ("index.native.ts", True)):
        _write(tmp_path, f"packages/lib/src/{name}", "export const f = 2;\n")
        head = _commit(tmp_path, name)
        added = [f"packages/lib/src/{name}"]
        moved = _MOD.sources_moved(tmp_path, base, added, [], ["packages/lib"], paths=False)
        assert moved is moves, name
        base = head


def test_an_import_by_a_package_s_own_name_counts_for_a_project_that_includes_its_files(
    tmp_path: Path,
) -> None:
    """`app`'s config includes `../lib/src`, so the compiler builds `lib`'s `src/use.ts`
    under `app`'s NodeNext options and `[".native", ""]`, and resolves its import of
    `@x/lib` by `lib`'s export `./src/index.js`, with no link: adding
    `src/index.native.ts` moves `app`'s import."""
    _write(tmp_path, "packages/lib/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    config = {"compilerOptions": _NATIVE, "include": ["src", "../lib/src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = ["packages/lib/src/index.native.ts"]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/app"], paths=False)
    assert moved == (False, frozenset({"packages/app"}))


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("window", ["added", "relinked"])
def test_an_import_by_the_root_package_s_own_name_counts_for_a_module_anywhere_below_it(
    tmp_path: Path, window: str, rewrite: bool
) -> None:
    """The checkout's root is `@x/lib`, which exports `./*` as `./*.js`, built under NodeNext
    and `[".native", ""]`. `app/use.ts` imports `@x/lib/src/api`, which the compiler
    resolves to `src/api.ts`, and to `src/api.native.ts` where a window adds it, or
    retargets the directory link `src` from `v1` to `v2`, which holds it (tsc 5.9.3). The
    pattern's directory is the root, `.`, which no path git reports begins with as a
    `./` prefix: it holds every path, so the window moves the import of the root's
    project."""
    manifest = {"name": "@x/lib", "type": "module", "exports": {"./*": "./*.js"}}
    _write(tmp_path, "package.json", json.dumps(manifest))
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    _write(tmp_path, "tsconfig.json", json.dumps(config))
    _write(tmp_path, "app/use.ts", 'import { f } from "@x/lib/src/api";\nexport { f };\n')
    if window == "added":
        _write(tmp_path, "src/api.ts", "export const f = 1;\n")
    else:
        for version in ("v1", "v2"):
            _write(tmp_path, f"{version}/api.ts", "export const f = 1;\n")
        _write(tmp_path, "v2/api.native.ts", "export const f = 2;\n")
        (tmp_path / "src").symlink_to("v1")
    base = _commit(tmp_path, "base")
    if window == "added":
        _write(tmp_path, "src/api.native.ts", "export const f = 2;\n")
        changed = "src/api.native.ts"
    else:
        (tmp_path / "src").unlink()
        (tmp_path / "src").symlink_to("v2")
        changed = "src"
    _commit(tmp_path, window)
    moved = _MOD.sources_moved_for(tmp_path, base, [changed], [], [], paths=rewrite)
    assert moved == (False, frozenset({""}))
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, changed, "--base", base, "--discovered", *paths)
    assert out.returncode == 0, out.stderr


# `app`'s configs, by the file each lies in, and whether tsc 5.9.3 builds `lib`'s
# `src/use.ts` under them
_APP_CONFIGS: dict[str, tuple[dict[str, Any], bool]] = {
    "sibling-base": (
        {
            "packages/app/tsconfig.json": {"extends": "./tsconfig.base.json"},
            "packages/app/tsconfig.base.json": {
                "compilerOptions": _NATIVE,
                "include": ["../lib/src"],
            },
        },
        True,
    ),
    "base-elsewhere": (
        {
            "packages/app/tsconfig.json": {"extends": "../../configs/app.json"},
            "configs/app.json": {"compilerOptions": _NATIVE, "include": ["../packages/lib/src"]},
        },
        True,
    ),
    "last-entry-of-a-chain": (
        {
            "packages/app/tsconfig.json": {"extends": ["./own.json", "./middle.json"]},
            "packages/app/own.json": {"include": ["src"]},
            "packages/app/middle.json": {"extends": "../../configs/app.json"},
            "configs/app.json": {"compilerOptions": _NATIVE, "include": ["../packages/lib/src"]},
        },
        True,
    ),
    "config-dir": (
        {
            "packages/app/tsconfig.json": {"extends": "../../configs/app.json"},
            "configs/app.json": {
                "compilerOptions": _NATIVE,
                "include": ["${configDir}/../lib/src"],
            },
        },
        True,
    ),
    "inherited-files": (
        {
            "packages/app/tsconfig.json": {"extends": "./base.json", "include": ["src"]},
            "packages/app/base.json": {"compilerOptions": _NATIVE, "files": ["../lib/src/use.ts"]},
        },
        True,
    ),
    "backslashes": (
        {"packages/app/tsconfig.json": {"compilerOptions": _NATIVE, "include": ["..\\lib\\src"]}},
        True,
    ),
    "unreadable-base": (
        {"packages/app/tsconfig.json": {"extends": "./base.json", "include": ["src"]}},
        True,
    ),
    "from-the-base-s-directory": (
        {
            "packages/app/tsconfig.json": {"extends": "../../configs/app.json"},
            "configs/app.json": {"compilerOptions": _NATIVE, "include": ["../lib/src"]},
        },
        False,
    ),
    "own-include-first": (
        {
            "packages/app/tsconfig.json": {"extends": "./base.json", "include": ["src"]},
            "packages/app/base.json": {"compilerOptions": _NATIVE, "include": ["../lib/src"]},
        },
        False,
    ),
    "base-not-installed": (
        {
            "packages/app/tsconfig.json": {
                "extends": "@repo/tsconfig/base.json",
                "compilerOptions": _NATIVE,
                "include": ["src"],
            }
        },
        False,
    ),
}


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("layout", list(_APP_CONFIGS))
def test_a_hash_import_counts_for_a_project_whose_extends_chain_includes_its_file(
    tmp_path: Path, layout: str, rewrite: bool
) -> None:
    """`lib` maps `#feature` to `./src/index.js`, which its `src/use.ts` imports, and `app`'s
    config builds `use.ts` under Node16 and `[".native", ""]` through an `include` or
    `files` its `extends` chain gives it, which resolves from the directory of the config
    that sets it, `${configDir}` from `app`'s, or through its own `include` written with
    backslashes, which the compiler reads as `/`. Adding `src/index.native.ts` moves that
    import (tsc 5.9.3 `--traceResolution`): the window names `app`, with the paths
    rewrite or without it, and `has-config` counts it. Where a config of the chain cannot
    be read, its `files` are unknown and may reach `lib`, so the window names `app` there
    too. An `include` of `app`'s own wins over the chain's, a base's `../lib/src` from
    `configs/` names no directory of `lib`, and an entry of a package no `node_modules`
    holds extends nothing: there the window names no project."""
    configs, moves = _APP_CONFIGS[layout]
    manifest = {"name": "@x/lib", "imports": {"#feature": "./src/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(manifest))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    for rel, config in configs.items():
        _write(tmp_path, rel, json.dumps(config))
    if layout == "unreadable-base":
        _write(tmp_path, "packages/app/base.json", "{not json")
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = ["packages/lib/src/index.native.ts"]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/app"], paths=rewrite)
    assert moved == (False, frozenset({"packages/app"} if moves else ()))
    flags = ["--base", base, *(["--workspace-paths"] if rewrite else []), "--", "packages/app"]
    out = _run("has-config", tmp_path, added[0], *flags)
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("layout", ["sibling-base", "inherited-files", "own-include-first"])
def test_a_manifest_selects_a_project_that_lists_a_file_it_is_nearest_to(
    tmp_path: Path, layout: str, rewrite: bool
) -> None:
    """`app`'s config builds `lib`'s `src/use.ts`, which imports `#feature`, and no
    `node_modules` links to `lib`. The window changes `packages/lib/package.json` alone, to
    map `#feature` to `./src/two.js` in place of `./src/index.js`, which moves that import
    (tsc 5.9.3 `--traceResolution`), so it selects `app`, whose directory the manifest is
    neither in nor above. Where `app`'s own `include` leaves `lib` out it selects none."""
    configs, listed = _APP_CONFIGS[layout]

    def manifest(target: str) -> None:
        data = {"name": "@x/lib", "imports": {"#feature": target}}
        _write(tmp_path, "packages/lib/package.json", json.dumps(data))

    manifest("./src/index.js")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    for rel, config in configs.items():
        _write(tmp_path, rel, json.dumps(config))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/two.ts", "export const f = 2;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    manifest("./src/two.js")
    _commit(tmp_path, "retargeted")
    flags = ["--base", base, *(["--workspace-paths"] if rewrite else []), "--", "packages/app"]
    for cmd in ("has-config", "filter"):
        out = _run(cmd, tmp_path, "packages/lib/package.json", *flags)
        assert out.returncode == 0, out.stderr
    assert out.stdout == (b"packages/app\0" if listed else b"")


_LIB, _NESTED, _ABOVE = (f"packages/{at}package.json" for at in ("lib/", "lib/src/", ""))


@pytest.mark.parametrize(
    ("held", "changed", "window", "selected"),
    [
        ([_LIB, _NESTED], _LIB, "edited", []),
        ([_LIB, _NESTED], _NESTED, "edited", ["packages/app"]),
        ([_LIB, _NESTED], _NESTED, "deleted", ["packages/app"]),
        ([_LIB], _NESTED, "added", ["packages/app"]),
        ([_LIB], _LIB, "deleted", ["packages/app"]),
        ([_LIB, _ABOVE], _ABOVE, "edited", []),
        ([_ABOVE], _ABOVE, "edited", ["packages/app"]),
        ([_LIB, "packages/lib/test/package.json"], "packages/lib/test/package.json", "edited", []),
        (["node_modules/dep/package.json"], "node_modules/dep/package.json", "edited", []),
        (["node_modules/up/package.json"], "node_modules/up/package.json", "edited", ["tools"]),
        (["node_modules/package.json"], "node_modules/package.json", "edited", ["tools"]),
        ([_LIB], "packages/app/package.json", "edited", ["packages/app"]),
        ([_LIB], "packages/web/package.json", "edited", ["packages/web"]),
    ],
    ids=[
        "past-a-nearer-one",
        "nearer-one",
        "nearer-one-deleted",
        "nearer-one-added",
        "deleted",
        "above-past-a-nearer-one",
        "above",
        "beside-the-listed-directory",
        "dependency-not-listed",
        "dependency-listed",
        "above-a-dependency-listed",
        "the-project-s-own",
        "another-project-s",
    ],
)
def test_a_manifest_selects_the_projects_that_list_a_file_in_its_scope_alone(
    tmp_path: Path, held: list[str], changed: str, window: str, selected: list[str]
) -> None:
    """`app` lists its own `src` and `../lib/src`, `web` its own `src`, and `tools` a file of
    the dependency `up` in the checkout's `node_modules`, which git tracks. A window that
    edits, adds or deletes one `package.json` selects the projects that list a file it is
    the nearest one to at either end, one in a `node_modules` or above it included (tsc
    5.9.3, `getPackageScopeForPath`), and no other."""
    for project, config in {
        "packages/app": {"include": ["src", "../lib/src"]},
        "packages/web": {"include": ["src"]},
        "tools": {"files": ["../node_modules/up/src/u.ts"]},
    }.items():
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps(config))
    for directory in ("packages/app", "packages/web", "tools"):
        _write(tmp_path, f"{directory}/package.json", json.dumps({"private": True}))
    for name in ("packages/app/src/a", "packages/web/src/w", "packages/lib/src/use"):
        _write(tmp_path, f"{name}.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/test/t.ts", "export const t = 1;\n")
    for name in ("up/src/u", "dep/src/d"):
        _write(tmp_path, f"node_modules/{name}.ts", "export const d = 1;\n")
    for manifest in held:
        _write(tmp_path, manifest, json.dumps({"imports": {"#feature": "./one.js"}}))
    base = _commit(tmp_path, "base")
    if window == "deleted":
        (tmp_path / changed).unlink()
    else:
        _write(tmp_path, changed, json.dumps({"imports": {"#feature": "./two.js"}}))
    _commit(tmp_path, window)
    listed_as = "--deleted-file-list" if window == "deleted" else "--changed-file-list"
    projects = ["packages/app", "packages/web", "tools"]
    out = _run("filter", tmp_path, changed, "--base", base, "--", *projects, listed_as=listed_as)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == selected


@pytest.mark.parametrize(
    ("case", "projects", "selected"),
    [
        ("directory-link", ["packages/app"], ["packages/app"]),
        ("linked-manifest", ["packages/app"], ["packages/app"]),
        ("referenced", ["packages/app"], ["packages/app"]),
        ("referenced-member", ["packages/app", "packages/lib"], ["packages/lib"]),
        ("listed-by-two", ["packages/app", "packages/lib"], ["packages/app", "packages/lib"]),
        ("refused", ["packages/app"], []),
    ],
    ids=[
        "directory-link",
        "linked-manifest",
        "referenced",
        "referenced-member",
        "listed-by-two",
        "refused",
    ],
)
def test_a_manifest_selects_each_member_whose_runs_compile_a_file_in_its_scope(
    tmp_path: Path, case: str, projects: list[str], selected: list[str]
) -> None:
    """`packages/lib/package.json` is the nearest one to `lib`'s `src/use.ts`. `app` lists
    that file through its own directory link `linked`, or the manifest is a link to
    `packages/lib.json`, which the window changes in its place. Or `app` references `lib`,
    whose project runs for `app` where no member names it, and for `lib` alone where one
    does, or each of the two lists the file. A project whose config holds a diagnostic,
    which scip-typescript refuses, is selected for none."""
    include = {
        "directory-link": ["linked/src"],
        "referenced": ["src"],
        "referenced-member": ["src"],
    }
    config: dict[str, Any] = {"include": include.get(case, ["src", "../lib/src"])}
    if case.startswith("referenced"):
        config["references"] = [{"path": "../lib"}]
    if case == "refused":
        config["compilerOptions"] = {"module": "none such"}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(config))
    _write(tmp_path, "packages/app/package.json", json.dumps({"private": True}))
    _write(tmp_path, "packages/app/src/a.ts", "export const a = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", "export const u = 1;\n")
    if case in ("referenced", "referenced-member", "listed-by-two"):
        leaf = {"compilerOptions": {"composite": True}, "include": ["src"]}
        _write(tmp_path, "packages/lib/tsconfig.json", json.dumps(leaf))
    if case == "directory-link":
        (tmp_path / "packages/app/linked").symlink_to("../lib")
    changed = "packages/lib/package.json"
    if case == "linked-manifest":
        (tmp_path / changed).symlink_to("../lib.json")
        changed = "packages/lib.json"
    _write(tmp_path, changed, json.dumps({"imports": {"#feature": "./one.js"}}))
    base = _commit(tmp_path, "base")
    _write(tmp_path, changed, json.dumps({"imports": {"#feature": "./two.js"}}))
    _commit(tmp_path, "retargeted")
    out = _run("filter", tmp_path, changed, "--base", base, "--", *projects)
    assert out.returncode == 0, out.stderr
    assert [p for p in out.stdout.decode().split("\0") if p] == selected


_LIB_INDEX = {"name": "@x/lib", "exports": {".": "./src/index.js"}}


@pytest.mark.parametrize("hoisted", [False, True], ids=["unlinked", "hoisted-link"])
def test_sources_moved_for_names_the_projects_whose_own_name_imports_the_window_moves(
    tmp_path: Path, hoisted: bool
) -> None:
    """`@x/lib` exports `./src/index.js` and `./sub` as `./sub/index.js`, whose directory
    holds `@x/sub`, a package of its own with no `exports`, and `test/t.ts` imports
    `@x/lib/sub`. `lib` and `lib/test`, which the package holds innermost, set
    `[".native", ""]` under NodeNext, and `app` and `lib/e2e` do not. Adding
    `sub/index.native.ts` moves the import of `@x/lib/sub` that the files of `lib` and of
    `test` make by the package's name, though `test`'s directory does not hold the file,
    and of no other project, `e2e`, which tries no `.native`, among them: the window names
    those two and moves no import through a link, whether a hoisted `node_modules/@x/lib`
    leads `app`, and the package itself, to it or not. The member filter selects them
    alone. An added file no such import takes, `src/helper.ts`, names none."""
    exports = {".": "./src/index.js", "./sub": "./sub/index.js"}
    _write(
        tmp_path, "packages/lib/package.json", json.dumps({"name": "@x/lib", "exports": exports})
    )
    _write(tmp_path, "packages/lib/sub/package.json", json.dumps({"name": "@x/sub"}))
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    native = {"compilerOptions": _NATIVE, "include": ["."]}
    for project in ("packages/lib", "packages/lib/test"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps(native))
    node = {"compilerOptions": {"module": "NodeNext", "moduleResolution": "NodeNext"}}
    for project in ("packages/app", "packages/lib/e2e"):
        _write(tmp_path, f"{project}/tsconfig.json", json.dumps(node))
    for name in ("src/index.ts", "sub/index.ts"):
        _write(tmp_path, f"packages/lib/{name}", "export const b = 1;\n")
    _write(tmp_path, "packages/lib/test/t.ts", 'import { b } from "@x/lib/sub";\nexport { b };\n')
    if hoisted:
        _write(tmp_path, ".gitignore", "node_modules/\n")
        (tmp_path / "node_modules/@x").mkdir(parents=True)
        (tmp_path / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/sub/index.native.ts", "export const b = 2;\n")
    head = _commit(tmp_path, "native")
    projects = ["packages/app", "packages/lib", "packages/lib/e2e", "packages/lib/test"]
    named = ["packages/lib", "packages/lib/test"]
    added = ["packages/lib/sub/index.native.ts"]
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], projects, paths=False)
    assert moved == (False, frozenset(named))
    assert _selected(tmp_path, projects, added[0], base=base) == named
    _write(tmp_path, "packages/lib/src/helper.ts", "export const h = 1;\n")
    _commit(tmp_path, "helper")
    added = ["packages/lib/src/helper.ts"]
    moved = _MOD.sources_moved_for(tmp_path, head, added, [], projects, paths=False)
    assert moved == (False, frozenset())


def _config_package(root: Path) -> None:
    """`@x/config`, installed, whose `exports` sends `./base` to a file TypeScript reads and
    the walk does not find by its path."""
    _write(
        root,
        "node_modules/@x/config/package.json",
        json.dumps({"name": "@x/config", "exports": {"./base": "./configs/base.json"}}),
    )
    _write(root, "node_modules/@x/config/configs/base.json", json.dumps({"compilerOptions": {}}))


@pytest.mark.parametrize(
    ("case", "rewrite"),
    [("unknown-reference", True), ("elsewhere", False), ("elsewhere", True)],
    ids=["unknown-reference", "elsewhere-linked", "elsewhere-rewrite"],
)
def test_sources_moved_reads_each_project_a_reference_reaches_under_its_own_options(
    tmp_path: Path, case: str, rewrite: bool
) -> None:
    """`app`, patched by the rewrite, sets `.native` and references `other`, whose `extends`
    entry the rewrite cannot follow, as it finds the config `@x/config`'s `exports` sends
    it to by no path, so it leaves `other` as it is: `app`'s own suffixes still apply to
    the alias `src/index.ts` it takes for the export `./src/index.js`. `apps/web`
    references `tools/ui`, which no member names, sets `.native` and links `@x/lib` from
    its own `node_modules`: the indexer builds it under its own options, so it resolves
    `@x/lib` itself, by the `require` export, with no alias. Adding
    `src/index.native.ts` moves the import either way."""
    conditions = {"exports": {".": {"import": "./src/import.js", "require": "./src/index.js"}}}
    _config_package(tmp_path)
    if case == "unknown-reference":
        app = {"compilerOptions": _NATIVE, "references": [{"path": "../other"}]}
        configs = {"tsconfig.json": {**app, "include": ["src"]}}
        index = {"exports": {".": "./src/index.js"}}
        _suffixed_workspace(tmp_path, index, configs, linked_in="packages/app")
        _write(tmp_path, "packages/other/package.json", json.dumps({"name": "@x/other"}))
        other = {"extends": "@x/config/base", "include": ["src"]}
        _write(tmp_path, "packages/other/tsconfig.json", json.dumps(other))
        projects = ["packages/app", "packages/lib", "packages/other"]
    else:
        _suffixed_workspace(tmp_path, conditions, {}, linked_in="tools/ui")
        web = {"files": [], "references": [{"path": "../../tools/ui"}]}
        _write(tmp_path, "apps/web/tsconfig.json", json.dumps(web))
        _write(tmp_path, "apps/web/package.json", json.dumps({"name": "@x/web"}))
        ui = {"compilerOptions": _NATIVE, "include": ["src"]}
        _write(tmp_path, "tools/ui/tsconfig.json", json.dumps(ui))
        _write(tmp_path, "tools/ui/package.json", json.dumps({"name": "@x/ui"}))
        projects = ["apps/web", "packages/lib"]
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const b = 2;\n")
    _commit(tmp_path, "head")
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], projects, paths=rewrite) is True


def test_sources_moved_takes_a_config_the_rewrite_patches_as_patched(tmp_path: Path) -> None:
    """`app` extends `@x/config/base.json`, whose `exports` map sends the entry to the file
    its path names, so the rewrite reads the chain and writes `app` the alias of `@x/lib`,
    which no link reaches: adding `src/index.ts` before the `src/index/index.ts` the alias
    named moves it."""
    exports = {"exports": {"./base.json": "./base.json"}}
    _write(
        tmp_path,
        "node_modules/@x/config/package.json",
        json.dumps({"name": "@x/config", **exports}),
    )
    _write(tmp_path, "node_modules/@x/config/base.json", json.dumps({"compilerOptions": {}}))
    _write(tmp_path, ".gitignore", "node_modules/\n")
    lib = {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    _write(tmp_path, "packages/lib/src/index/index.ts", "export const b = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    app = {"extends": "@x/config/base.json", "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(app))
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.ts", "export const b = 2;\n")
    _commit(tmp_path, "head")
    added = ["packages/lib/src/index.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], ["packages/app"], paths=True) is True


_NODE_NEXT = {"module": "NodeNext", "moduleResolution": "NodeNext"}
_NODE_NEXT_NATIVE = {**_NODE_NEXT, "moduleSuffixes": [".native", ""]}
_OUT_DIR = {"outDir": "${configDir}/dist", "rootDir": "${configDir}/src"}


@pytest.mark.parametrize("rewrite", [False, True], ids=["linked", "rewrite"])
@pytest.mark.parametrize("moves", [True, False], ids=["in-the-named-config", "beside-it"])
@pytest.mark.parametrize(
    ("options", "target", "adds"),
    [
        ({"moduleSuffixes": [".native", ""]}, "./src/api.js", "src/api.native.ts"),
        (_OUT_DIR, "./dist/feature.js", "src/feature.ts"),
    ],
    ids=["suffixes", "out-dir"],
)
@pytest.mark.parametrize(
    ("field", "spec", "found"),
    [
        ({"tsconfig": "settings.json"}, "@x/settings", "tsconfig.json"),
        ({"exports": {".": "./settings.json"}}, "@x/settings", "tsconfig.json"),
        ({"exports": {"./base": "./settings.json"}}, "@x/settings/base", "base.json"),
        ({"typesVersions": {"*": {"base": ["./settings.json"]}}}, "@x/settings/base", "base.json"),
    ],
    ids=["tsconfig-field", "exports", "exports-subpath", "types-versions"],
)
def test_a_config_extending_a_package_reads_the_options_of_the_config_the_package_names(
    tmp_path: Path,
    field: dict[str, Any],
    spec: str,
    found: str,
    options: dict[str, Any],
    target: str,
    adds: str,
    moves: bool,
    rewrite: bool,
) -> None:
    """`lib`'s config extends `@x/settings`, or `@x/settings/base`, installed, whose
    `package.json` names `settings.json` in its `tsconfig` field, in its `exports` for `.`
    or `./base`, or in its `typesVersions` for `base` under `*`, beside the `tsconfig.json`
    or `base.json` a lookup by the entry's path finds: the compiler reads `settings.json`
    alone, as `_extended_place` finds it. `src/use.ts` imports `#feature`, which `lib`
    maps to `./src/api.js`, or to `./dist/feature.js`: adding `src/api.native.ts` moves
    the import where `settings.json` sets NodeNext and `[".native", ""]` beside an empty
    config, and adding `src/feature.ts` where it sets NodeNext and an `outDir` and a
    `rootDir` below `${configDir}`, under which the compiler reads `src/feature.ts` as the
    source of `dist/feature.js` (`_emitted`); neither moves it where only the config
    beside `settings.json` sets those options (tsc 5.9.3)."""
    with_options = {**_NODE_NEXT, **options}
    named, beside = (with_options, None) if moves else (_NODE_NEXT, with_options)
    settings = {"name": "@x/settings", **field}
    _write(tmp_path, "node_modules/@x/settings/package.json", json.dumps(settings))
    named_config = json.dumps({"compilerOptions": named})
    _write(tmp_path, "node_modules/@x/settings/settings.json", named_config)
    beside_config = json.dumps({"compilerOptions": beside} if beside else {})
    _write(tmp_path, f"node_modules/@x/settings/{found}", beside_config)
    _write(tmp_path, ".gitignore", "node_modules/\n")
    lib = {"name": "@x/lib", "imports": {"#feature": target}}
    _write(tmp_path, "packages/lib/package.json", json.dumps(lib))
    _write(tmp_path, "packages/lib/tsconfig.json", json.dumps({"extends": spec}))
    _write(tmp_path, "packages/lib/src/api.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/lib/src/use.ts", 'import { f } from "#feature";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = [f"packages/lib/{adds}"]
    _write(tmp_path, added[0], "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/lib"], paths=rewrite)
    assert moved == (False, frozenset({"packages/lib"} if moves else ()))
    paths = ["--workspace-paths"] if rewrite else []
    out = _run("has-config", tmp_path, added[0], "--base", base, "--discovered", *paths)
    assert out.returncode == (0 if moves else 1), out.stderr


@pytest.mark.parametrize("moves", [True, False], ids=["in-the-named-config", "beside-it"])
def test_a_config_the_rewrite_patches_tries_the_suffixes_of_the_config_a_package_names_on_aliases(
    tmp_path: Path, moves: bool
) -> None:
    """`app` extends `@x/settings`, installed, whose `exports` names `settings.json` for
    `.` beside the `tsconfig.json` a lookup by the entry's path finds, which the rewrite
    reads to patch `app` with the alias of `@x/lib`, `src/index.ts`, while the compiler
    reads `settings.json` alone and tries its suffixes on the alias. Where `settings.json`
    sets NodeNext and `[".native"]`, with no empty entry, beside a config that sets
    NodeNext alone, no file takes the import of `@x/lib` at the base, and the
    `src/index.native.tsx` the window adds does, as the compiler tries each extension it
    adds after the suffix; where only `tsconfig.json` sets those suffixes, the import
    takes `src/index.ts` at both ends (tsc 5.9.3)."""
    with_suffixes = {**_NODE_NEXT, "moduleSuffixes": [".native"]}
    named, beside = (with_suffixes, _NODE_NEXT) if moves else (_NODE_NEXT, with_suffixes)
    settings = {"name": "@x/settings", "exports": {".": "./settings.json"}}
    _write(tmp_path, "node_modules/@x/settings/package.json", json.dumps(settings))
    named_config = json.dumps({"compilerOptions": named})
    _write(tmp_path, "node_modules/@x/settings/settings.json", named_config)
    beside_config = json.dumps({"compilerOptions": beside})
    _write(tmp_path, "node_modules/@x/settings/tsconfig.json", beside_config)
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "packages/lib/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    app = {"extends": "@x/settings", "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(app))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    added = ["packages/lib/src/index.native.tsx"]
    _write(tmp_path, added[0], "export const f = 2;\n")
    _commit(tmp_path, "head")
    moved = _MOD.sources_moved_for(tmp_path, base, added, [], ["packages/app"], paths=True)
    assert moved == (moves, frozenset())
    out = _run(
        "has-config", tmp_path, added[0], "--base", base, "--workspace-paths", "packages/app"
    )
    assert out.returncode == (0 if moves else 1), out.stderr


def test_a_config_the_rewrite_patches_under_suffixes_unknown_takes_any_module_of_a_package(
    tmp_path: Path,
) -> None:
    """`app` extends `@x/settings/base`, installed, whose `typesVersions` maps `base` to
    `v4/base.json` for TypeScript 4.0 and later, which sets `[".native", ""]`, while the
    `base.json` a lookup by the entry's path finds sets none. The check does not test a
    version range (`_extended_place`), so the suffixes the compiler tries are unknown, and
    the rewrite, which reads `base.json`, patches `app` with the alias of `@x/lib`,
    `src/index.ts`, which the compiler tries under `.native` (tsc 5.9.3): adding
    `src/index.native.ts` moves the import, as any module the window adds below `lib`
    does."""
    settings = {"name": "@x/settings", "typesVersions": {">=4.0": {"base": ["./v4/base.json"]}}}
    _write(tmp_path, "node_modules/@x/settings/package.json", json.dumps(settings))
    base_config = json.dumps({"compilerOptions": _NODE_NEXT})
    _write(tmp_path, "node_modules/@x/settings/base.json", base_config)
    ranged_config = json.dumps({"compilerOptions": _NODE_NEXT_NATIVE})
    _write(tmp_path, "node_modules/@x/settings/v4/base.json", ranged_config)
    _write(tmp_path, ".gitignore", "node_modules/\n")
    _write(tmp_path, "packages/lib/package.json", json.dumps(_LIB_INDEX))
    _write(tmp_path, "packages/lib/src/index.ts", "export const f = 1;\n")
    _write(tmp_path, "packages/app/package.json", json.dumps({"name": "@x/app"}))
    app = {"extends": "@x/settings/base", "include": ["src"]}
    _write(tmp_path, "packages/app/tsconfig.json", json.dumps(app))
    _write(tmp_path, "packages/app/src/use.ts", 'import { f } from "@x/lib";\nexport { f };\n')
    base = _commit(tmp_path, "base")
    _write(tmp_path, "packages/lib/src/index.native.ts", "export const f = 2;\n")
    _commit(tmp_path, "native")
    added = ["packages/lib/src/index.native.ts"]
    assert _MOD.sources_moved(tmp_path, base, added, [], ["packages/app"], paths=True) is True
    out = _run(
        "has-config", tmp_path, added[0], "--base", base, "--workspace-paths", "packages/app"
    )
    assert out.returncode == 0, out.stderr
