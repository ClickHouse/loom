"""Projects and file ownership as the TypeScript compiler's file lists give them.

These run the real compiler through `tsconfig_files.mjs`; a tree without node or
the `typescript` package skips them (`ts_compiler`). Nothing here is a
hand-written compiler answer.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_VENDOR = _HARNESS / "vendor"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, _HARNESS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PROJECTS = _load("scip_ts_projects")
_MERGE = _load("scip_merge_indexes")


def _repo(root: Path, files: dict[str, Any]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)


def _discover(root: Path) -> list[str]:
    return _PROJECTS.discover_umbrella_projects(root)


@pytest.mark.usefixtures("ts_compiler")
def test_projects_are_found_under_include_and_under_references(tmp_path: Path) -> None:
    """A root that reaches its sources through `include` (issue #1960) has the
    member configs beneath it as its projects, as one that references them has."""
    by_include = tmp_path / "include"
    _repo(
        by_include,
        {
            "tsconfig.json": {"files": [], "include": ["packages/*/src"]},
            "packages/a/tsconfig.json": {"include": ["src"]},
            "packages/a/src/a.ts": "export const a = 1;\n",
            "packages/b/tsconfig.json": {"include": ["src"]},
            "packages/b/src/b.ts": "export const b = 1;\n",
        },
    )
    # the root's own files are the residual member, empty here
    assert _discover(by_include) == ["packages/a", "packages/b", "."]

    by_reference = tmp_path / "references"
    _repo(
        by_reference,
        {
            "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
            "a/tsconfig.json": {"include": ["*.ts"]},
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": {"include": ["*.ts"]},
            "b/b.ts": "export const b = 1;\n",
        },
    )
    assert _discover(by_reference) == ["a", "b"]


def _documents(path: Path) -> dict[str, str]:
    sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    finally:
        sys.path.remove(str(_VENDOR))
    index = scip_pb2.Index()
    index.ParseFromString(path.read_bytes())
    return {doc.relative_path: doc.text for doc in index.documents}


def _merge_runs(root: Path, targets: list[str], known: list[str], tmp: Path) -> dict[str, str]:
    """What the merge keeps when each target's indexer emitted the files its
    compiler list holds, tagged with the target that emitted them."""
    tmp.mkdir()
    tree = _PROJECTS.load_tree(root)
    sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    finally:
        sys.path.remove(str(_VENDOR))
    parts = []
    for target in targets:
        index = scip_pb2.Index()
        index.metadata.project_root = "file:///repo"
        for name in tree.entry(_PROJECTS._member_config(target, root))["fileNames"]:
            doc = index.documents.add()
            doc.relative_path = name
            doc.text = target
        part = tmp / f"{len(parts)}.scip"
        part.write_bytes(index.SerializeToString())
        parts.append(part)
    out = tmp / "merged.scip"
    _MERGE.merge_indexes(parts, out, targets, known, None, root, tree)
    return _documents(out)


@pytest.mark.usefixtures("ts_compiler")
def test_a_file_outside_every_directory_is_kept_by_its_owner_and_reindexed_when_it_changes(
    tmp_path: Path,
) -> None:
    """`a` compiles `shared/x.ts`, which lies in no project's directory (issue
    #1958, case 2). The merge keeps its document from `a` whether or not `b` ran,
    and a change to it reindexes `a`, which the directory rule alone does not."""
    _repo(
        tmp_path / "repo",
        {
            "tsconfig.json": {"files": [], "references": [{"path": "a"}, {"path": "b"}]},
            "a/tsconfig.json": {"files": ["a.ts", "../shared/x.ts"]},
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": {"files": ["b.ts"]},
            "b/b.ts": "export const b = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
        },
    )
    repo = tmp_path / "repo"
    members = _discover(repo)
    assert members == ["a", "b"]
    changed = ["shared/x.ts"]
    # main's rule looks at directories, and no directory holds the file
    assert _PROJECTS.select_projects_for_delta(members, changed) == []
    changed_list = tmp_path / "changed"
    changed_list.write_bytes(b"shared/x.ts\0")
    proc = subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_projects.py"), "filter"]
        + ["--changed-file-list", str(changed_list), "--checkout", str(repo), "--", *members],
        env={**os.environ},
        check=True,
        capture_output=True,
    )
    assert proc.stdout == b"a\0"
    # a full run and a run of `a` alone write the same rows for `a`
    full = _merge_runs(repo, members, members, tmp_path / "full")
    only_a = _merge_runs(repo, ["a"], members, tmp_path / "delta")
    assert full == {"a/a.ts": "a", "shared/x.ts": "a", "b/b.ts": "b"}
    assert only_a == {"a/a.ts": "a", "shared/x.ts": "a"}


def test_a_pass_that_cannot_read_the_compiler_stops_with_a_message(tmp_path: Path) -> None:
    _repo(tmp_path, {"tsconfig.json": {"include": ["*.ts"]}, "a.ts": "export const a = 1;\n"})
    proc = subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_projects.py"), "discover", str(tmp_path)],
        env={**os.environ, "SCIP_TS_NODE": str(tmp_path / "no-node")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "cannot read the TypeScript projects" in proc.stderr
    assert proc.stdout == ""
