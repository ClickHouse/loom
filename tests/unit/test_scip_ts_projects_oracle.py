"""TypeScript project discovery, delta selection and merge ownership.

Every test that asks what TypeScript returns runs the real compiler through
`tsconfig_files.mjs`; there is no hand-written oracle record. Tests skip only
when node or a TypeScript package with the compiler API is absent.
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

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_SCRIPT = _SCRIPTS / "scip_ts_projects.py"
_MERGE_SCRIPT = _SCRIPTS / "scip_merge_indexes.py"
_ORACLE = _SCRIPTS / "tsconfig_files.mjs"
_VENDOR = _SCRIPTS / "vendor"
_SPEC = importlib.util.spec_from_file_location("scip_ts_projects_oracle", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_SPEC_MERGE = importlib.util.spec_from_file_location("scip_merge_for_oracle", _MERGE_SCRIPT)
_MERGE = importlib.util.module_from_spec(_SPEC_MERGE)
_SPEC_MERGE.loader.exec_module(_MERGE)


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


@pytest.fixture
def compiler(monkeypatch: Any) -> str:
    if not shutil.which("node"):
        pytest.skip("node is absent")
    typescript = _typescript_dir()
    if typescript is None:
        pytest.skip("the typescript package is absent")
    monkeypatch.setenv("SCIP_TS_ORACLE_TYPESCRIPT", typescript)
    return typescript


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        _write(root, rel, text)
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return root


def _commit(root: Path, message: str = "change") -> str:
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _scip_pb2() -> Any:
    if str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    import scip_pb2

    return scip_pb2


def _part(path: Path, docs: list[str], tag: str) -> None:
    if not docs:
        path.write_bytes(b"")
        return
    scip_pb2 = _scip_pb2()
    index = scip_pb2.Index()
    index.metadata.project_root = "file:///repo"
    for rel in docs:
        doc = index.documents.add()
        doc.relative_path = rel
        doc.text = tag
    path.write_bytes(index.SerializeToString())


def _plan_fields(records: list[tuple[str, ...]]) -> tuple[dict, dict, list, list]:
    fields = [field for record in records for field in record]
    runs: dict[str, str] = {}
    emitters: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    configs: list[str] = []
    i = 0
    while i < len(fields):
        kind = fields[i]
        if kind == "config":
            configs.append(fields[i + 1])
            i += 2
        elif kind == "index":
            runs[fields[i + 1]] = fields[i + 2]
            i += 5
        elif kind == "emitter":
            emitters[fields[i + 1]] = fields[i + 2]
            i += 3
        elif kind == "merge":
            pairs.append((fields[i + 1], fields[i + 2]))
            i += 3
        else:
            raise AssertionError(kind)
    return runs, emitters, pairs, configs


def _run_docs(root: Path, arg: str, tree: Any) -> list[str]:
    raw = root / arg if not os.path.isabs(arg) else Path(arg)
    config = raw / "tsconfig.json" if raw.is_dir() else raw
    if config.name == "tsconfig.scip.json" and config.is_file():
        payload = _MOD.run_oracle(root, [_MOD._checkout_rel(root, config)])
        entries = (payload or {}).get("configs") or []
        return list(entries[0].get("fileNames") or []) if entries else []
    if config.name.startswith(".scip-root.") and config.is_file():
        data = json.loads(config.read_text())
        return [
            (config.parent / name).resolve().relative_to(root.resolve()).as_posix()
            for name in data.get("files", [])
        ]
    if config.name.startswith(".scip-norefs.") and config.is_file():
        data = json.loads(config.read_text())
        extends = str(data.get("extends", ""))
        original = (config.parent / extends).resolve()
        entry = tree.entry(_MOD._checkout_rel(root, original))
        return list(entry["fileNames"]) if entry is not None else []
    entry = tree.entry(_MOD._checkout_rel(root, config))
    if entry is None or not entry["parsed"]:
        return []
    return list(entry["fileNames"])


def _merged(
    root: Path, targets: list[str], known: list[str] | None = None, tree: Any = None
) -> dict[str, Any]:
    if tree is None:
        tree = _MOD.load_tree(root)
    known = targets if known is None else known
    records = _MOD.write_plan(root, targets, known, tree)
    runs, emitters, pairs, configs = _plan_fields(records)
    pair_member_for_run: dict[str, str] = {}
    for run, member in pairs:
        pair_member_for_run.setdefault(run, member)
    work = root.parent / f"{root.name}-parts"
    work.mkdir(exist_ok=True)
    parts: dict[str, Path] = {}
    docs: dict[str, list[str]] = {}
    for run, arg in runs.items():
        docs[run] = _run_docs(root, arg, tree)
        tag = emitters.get(run, pair_member_for_run.get(run, arg))
        part = work / f"part.{run}.scip"
        _part(part, docs[run], tag)
        parts[run] = part
    for config in configs:
        Path(config).unlink(missing_ok=True)
    out = work / "merged.scip"
    _MERGE.merge_indexes(
        [parts[run] for run, _member in pairs],
        out,
        [member for _run, member in pairs],
        known,
        [emitters.get(run, member) for run, member in pairs],
        checkout=root,
        tree=tree,
    )
    scip_pb2 = _scip_pb2()
    index = scip_pb2.Index()
    index.ParseFromString(out.read_bytes())
    kept = {doc.relative_path: doc.text for doc in index.documents}
    return {
        "runs": runs,
        "pairs": pairs,
        "docs": docs,
        "kept": kept,
        "tree": tree,
    }


def _selection(
    root: Path,
    base_rev: str,
    changed: list[str],
    deleted: list[str] | None = None,
) -> tuple[list[str], list[str], Any, Any]:
    tree = _MOD.load_tree(root)
    base_tree = _MOD.build_base_tree(root, base_rev)
    members = _MOD.discover_umbrella_projects(root, tree=tree)
    expanded = _MOD.expanded_config_paths(root, tree=tree)
    selected = _MOD.select_projects_for_delta(members, changed, expanded, tree, root, base_tree)
    return members, selected, tree, base_tree


def _oracle(checkout: Path, typescript: str | None, *configs: str) -> dict[str, Any]:
    node = shutil.which("node")
    assert node
    argv = [node, str(_ORACLE)]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout), *configs]
    proc = subprocess.run(argv, capture_output=True, check=False)
    return json.loads(proc.stdout or b"{}")


# ---------------------------------------------------------------------------
# conservative reader and small pure helpers
# ---------------------------------------------------------------------------


def test_solution_style_shape_reads_from_the_text_alone() -> None:
    assert _MOD.is_umbrella_tsconfig({"files": [], "references": [{"path": "packages/app"}]})
    assert _MOD.is_umbrella_tsconfig({"files": [], "include": [], "references": [{"path": "a"}]})
    assert not _MOD.is_umbrella_tsconfig(
        {"files": [], "include": ["src"], "references": [{"path": "a"}]}
    )
    assert not _MOD.is_umbrella_tsconfig({"references": [{"path": "packages/app"}]})


def test_trailing_comma_reader_keeps_commas_inside_strings() -> None:
    text = '{\n  "paths": { "@/*": ["./a,]"], },\n  "x": "a,}",\n}\n'
    assert _MOD.parse_tsconfig_text(text) == {"paths": {"@/*": ["./a,]"]}, "x": "a,}"}
    assert '{"x": "a,}"}' == _MOD.strip_trailing_commas('{"x": "a,}",}')


def test_fallback_raw_files_stay_in_reads_config_dir(tmp_path: Path) -> None:
    config = tmp_path / "packages" / "c" / "tsconfig.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"include": ["${configDir}/../shared/**/*.ts"]}))
    assert not _MOD._raw_files_stay_in(config)
    inside = tmp_path / "packages" / "inside" / "tsconfig.json"
    inside.parent.mkdir(parents=True)
    inside.write_text(json.dumps({"include": ["${configDir}/src/**/*.ts"]}))
    assert _MOD._raw_files_stay_in(inside)


def test_solution_discovery_without_node_reads_raw_references(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
            ),
            "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/app/src/a.ts": "export const a = 1;\n",
            "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/lib/src/b.ts": "export const b = 1;\n",
        },
    )
    monkeypatch.setenv("SCIP_TS_NODE", "/nonexistent-node")
    assert _MOD.discover_umbrella_projects(tmp_path) == ["packages/app", "packages/lib"]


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


def test_a_generated_residual_config_compiles_only_its_residual_files(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "hub"}]}),
            "hub/tsconfig.json": json.dumps({"include": ["child", "residual"]}),
            "hub/child/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "hub/child/a.ts": "export const a = 1;\n",
            "hub/residual/r.ts": "export const r = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["hub/child", "hub"]
    records = _MOD.write_plan(tmp_path, members, members)
    generated = [record[1] for record in records if record[0] == "config"]
    assert len(generated) == 1
    config_path = Path(generated[0])
    config = json.loads(config_path.read_text())
    assert config["files"] == ["residual/r.ts"]
    assert config["include"] == []
    proc = subprocess.run(
        [
            shutil.which("node") or "node",
            str(Path(compiler, "typescript", "bin", "tsc")),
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
    assert listed == ["hub/residual/r.ts"]
    for path in generated:
        Path(path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# the oracle reads what the indexer reads
# ---------------------------------------------------------------------------


def test_the_oracle_parses_configs_with_diagnostics_as_advisory(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "extends": "@tsconfig/node20/tsconfig.json",
                    "files": [],
                    "references": [{"path": "a"}, {"path": "b"}],
                }
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    payload = _oracle(tmp_path, compiler, "tsconfig.json")
    entry = payload["configs"][0]
    assert entry["parsed"] is True
    assert entry["projectReferences"] == ["a", "b"]
    assert entry["errors"]
    assert _MOD.discover_umbrella_projects(tmp_path) == ["a", "b"]
    merged = _merged(tmp_path, ["a", "b"])
    assert set(merged["kept"]) == {"a/src/a.ts", "b/src/b.ts"}


def test_an_unknown_root_option_does_not_block_reference_expansion(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "compilerOptions": {"bogusUnknownOption": True},
                    "references": [{"path": "a"}, {"path": "b"}],
                }
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    assert _MOD.discover_umbrella_projects(tmp_path) == ["a", "b"]
    merged = _merged(tmp_path, ["a", "b"])
    assert set(merged["kept"]) == {"a/src/a.ts", "b/src/b.ts"}


def test_a_config_change_selects_its_project_and_its_referrers(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../a"}]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"include": ["src"], "compilerOptions": {"strict": True}}),
    )
    _commit(tmp_path, "change a config")
    _members, selected, _tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a", "b"]
    tree_a = _MOD.load_tree(tmp_path)
    assert tree_a.configs["a/tsconfig.json"]["parsed"]
    assert tree_a.configs["b/tsconfig.json"]["projectReferences"] == ["a"]


def test_the_oracle_records_extended_source_files(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/a"}, {"path": "packages/b"}]}
            ),
            "tsconfig.base.json": json.dumps({"compilerOptions": {"strict": True}}),
            "packages/a/tsconfig.json": json.dumps(
                {"extends": "../../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/a/src/a.ts": "export const a = 1;\n",
            "packages/b/tsconfig.json": json.dumps(
                {"extends": "../../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/b/src/b.ts": "export const b = 1;\n",
        },
    )
    payload = _oracle(tmp_path, compiler, "packages/a/tsconfig.json")
    assert payload["configs"][0]["extendedSourceFiles"] == ["tsconfig.base.json"]
    tree = _MOD.load_tree(tmp_path)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    assert members == ["packages/a", "packages/b"]
    expanded = _MOD.expanded_config_paths(tmp_path, tree=tree)
    assert (
        _MOD.select_projects_for_delta(members, ["tsconfig.base.json"], expanded, tree) == members
    )


def test_the_oracle_reads_jsconfig_defaults_only_when_compiler_options_exists(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "web/jsconfig.json": json.dumps({"include": ["src"]}),
            "web/src/a.js": "export const a = 1;\n",
        },
    )
    payload = _oracle(tmp_path, compiler, "web/jsconfig.json")
    entry = payload["configs"][0]
    assert entry["parsed"] is True
    assert entry["fileNames"] == []
    assert entry["errors"] == []
    _write(
        tmp_path,
        "web/jsconfig.json",
        json.dumps({"compilerOptions": {}, "include": ["src"]}),
    )
    payload = _oracle(tmp_path, compiler, "web/jsconfig.json")
    assert payload["configs"][0]["fileNames"] == ["web/src/a.js"]


def test_the_oracle_matches_tsc_for_js_and_jsonc(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": '{\n  // solution root\n  "files": [],\n  "references": [ { "path": "a" }, ],\n}\n',
            "a/tsconfig.json": json.dumps(
                {
                    "extends": "./base.json",
                    "include": ["src"],
                    "compilerOptions": {"outDir": "dist"},
                }
            ),
            "a/base.json": json.dumps({"compilerOptions": {"strict": True}}),
            "a/src/a.ts": "export const a = 1;\n",
            "broken.json": "[1, 2]",
        },
    )
    payload = _oracle(tmp_path, compiler, "tsconfig.json", "a/tsconfig.json", "broken.json")
    by_path = {entry["path"]: entry for entry in payload["configs"]}
    assert payload["fallback"] is None
    assert by_path["tsconfig.json"]["projectReferences"] == ["a"]
    assert by_path["a/tsconfig.json"]["fileNames"] == ["a/src/a.ts"]
    assert by_path["a/tsconfig.json"]["extendedSourceFiles"] == ["a/base.json"]
    assert by_path["a/tsconfig.json"]["outputs"] == {"outDir": "a/dist"}
    assert by_path["broken.json"]["parsed"] is False
    assert by_path["broken.json"]["errors"]


def test_a_ts18003_diagnostic_is_filtered_by_code(tmp_path: Path, compiler: str) -> None:
    _repo(tmp_path, {"tsconfig.json": json.dumps({"include": ["nothing/**/*.ts"]})})
    payload = _oracle(tmp_path, compiler, "tsconfig.json")
    entry = payload["configs"][0]
    assert entry["parsed"] is True
    assert entry["fileNames"] == []
    assert entry["errors"] == []
    assert _MOD.discover_umbrella_projects(tmp_path) == []


def test_config_paths_are_passed_on_stdin(tmp_path: Path, compiler: str, monkeypatch: Any) -> None:
    _repo(tmp_path, {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": ""})
    real_run = _MOD.subprocess.run
    calls: list[tuple[list[str], bytes | None]] = []

    def spy(argv: list[str], **kwargs: Any) -> Any:
        calls.append((list(argv), kwargs.get("input")))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(_MOD.subprocess, "run", spy)
    payload = _MOD.run_oracle(tmp_path, ["tsconfig.json"], compiler)
    assert payload is not None
    assert calls
    argv, stdin = calls[0]
    assert "tsconfig.json" not in argv
    assert stdin is not None and b"tsconfig.json" in stdin


def test_typescript_is_resolved_through_scip_typescript_and_api_is_checked(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    layout = tmp_path / "node_modules"
    top = layout / "typescript"
    top.mkdir(parents=True)
    (top / "package.json").write_text(
        json.dumps(
            {
                "name": "typescript",
                "version": "7.0.2",
                "main": "index.js",
                "exports": {".": "./index.js"},
            }
        )
    )
    (top / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    nested = layout / "@sourcegraph" / "scip-typescript" / "node_modules"
    nested.mkdir(parents=True)
    os.symlink(Path(compiler, "typescript"), nested / "typescript")
    (layout / "@sourcegraph" / "scip-typescript" / "package.json").write_text(
        json.dumps({"name": "@sourcegraph/scip-typescript", "version": "0.4.0"})
    )
    _repo(
        tmp_path / "repo",
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
        },
    )
    payload = _oracle(tmp_path / "repo", str(layout), "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"] != "7.0.2"
    with_top_level = _oracle(tmp_path / "repo", str(top.parent), "tsconfig.json")
    assert with_top_level["fallback"] is None
    bad_root = tmp_path.parent / f"{tmp_path.name}-bad"
    bad = bad_root / "node_modules"
    bad_type = bad / "typescript"
    bad_type.mkdir(parents=True)
    (bad_type / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.0.2", "main": "index.js"})
    )
    (bad_type / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    monkeypatch.delenv("SCIP_TS_ORACLE_TYPESCRIPT", raising=False)
    fallback = _oracle(tmp_path / "repo", str(bad), "tsconfig.json")
    assert fallback["fallback"]
    assert "compiler API" in fallback["fallback"]


def test_the_checkout_typescript_copy_is_not_preferred(tmp_path: Path, compiler: str) -> None:
    repo = tmp_path / "repo"
    fake = repo / "node_modules" / "typescript"
    fake.mkdir(parents=True)
    (fake / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "9.9.9", "main": "index.js"})
    )
    (fake / "index.js").write_text("module.exports = {version: '9.9.9'};\n")
    _repo(repo, {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": ""})
    payload = _oracle(repo, compiler, "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"] != "9.9.9"


def test_a_persisted_tree_is_read_without_running_the_oracle_again(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    _repo(tmp_path, {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": ""})
    tree_path = tmp_path.parent / f"{tmp_path.name}-tree.json"
    tree = _MOD.load_or_build_tree(tmp_path, tree_path)
    assert tree.entry("tsconfig.json")["fileNames"] == ["src/a.ts"]
    assert tree_path.is_file()
    assert _MOD.read_tree_file(tree_path) is not None
    monkeypatch.setattr(
        _MOD,
        "run_oracle",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("oracle ran")),
    )
    again = _MOD.load_or_build_tree(tmp_path, tree_path)
    assert again.entry("tsconfig.json")["fileNames"] == ["src/a.ts"]


# ---------------------------------------------------------------------------
# discovery and ownership through the real compiler and the real merge
# ---------------------------------------------------------------------------


def test_root_files_stay_beside_a_root_level_explicit_config(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": ["root.ts"], "references": [{"path": "./tsconfig.app.json"}]}
            ),
            "tsconfig.app.json": json.dumps({"composite": True, "files": ["app.ts"]}),
            "root.ts": "export const r = 1;\n",
            "app.ts": "export const a = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["tsconfig.app.json", "."]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"root.ts", "app.ts"}


def test_sibling_configs_in_one_directory_keep_their_own_files(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["packages"]}),
            "packages/app/tsconfig.json": json.dumps({"include": ["src", "tests"]}),
            "packages/app/tsconfig.build.json": json.dumps({"include": ["src"]}),
            "packages/app/src/a.ts": "export const a = 1;\n",
            "packages/app/tests/t.test.ts": "export const t = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert "packages/app" in members
    assert "packages/app/tsconfig.build.json" in members
    merged = _merged(tmp_path, members)
    assert {"packages/app/src/a.ts", "packages/app/tests/t.test.ts"} <= set(merged["kept"])


def test_removing_a_file_from_a_members_last_files_list_reindexes_every_member(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    head = _commit(tmp_path, "drop last owner")
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == members
    full = _merged(tmp_path, members, members, tree)
    assert set(full["kept"]) == {"a/local.ts", "b/local.ts"}
    assert head


def test_two_projects_in_one_directory_are_both_discovered_and_kept(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "references": [{"path": "./pkg"}, {"path": "./pkg/tsconfig.app.json"}],
                }
            ),
            "pkg/tsconfig.json": json.dumps({"composite": True, "files": ["lib.ts"]}),
            "pkg/lib.ts": "export const l = 1;\n",
            "pkg/tsconfig.app.json": json.dumps({"composite": True, "files": ["app.ts"]}),
            "pkg/app.ts": "export const a = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg", "pkg/tsconfig.app.json"]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"pkg/lib.ts", "pkg/app.ts"}


def test_a_member_file_outside_its_directory_is_kept_by_its_emitter(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps(
                {"compilerOptions": {"rootDir": ".."}, "files": ["local.ts", "../b/shared.ts"]}
            ),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "b/shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    merged = _merged(tmp_path, members)
    assert merged["kept"]["b/shared.ts"] == "a"
    assert set(merged["kept"]) == {"a/local.ts", "b/local.ts", "b/shared.ts"}
    # a filtered merge that selects only a still keeps a's outside document
    tree = _MOD.load_tree(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "b/shared.ts").write_text("export const s = 2;\n")
    head = _commit(tmp_path, "touch shared")
    _members, selected, head_tree, _base_tree = _selection(tmp_path, base, ["b/shared.ts"])
    assert selected == ["a"]
    partial = _merged(tmp_path, selected, members, head_tree)
    assert partial["kept"]["b/shared.ts"] == "a"
    assert head and tree and _members


def test_a_failed_outside_emitter_marks_its_paths_failed(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../b/shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "b/shared.ts": "export const s = 1;\n",
        },
    )
    assert _MERGE.failed_paths(["a/local.ts", "b/shared.ts", "b/local.ts"], set(), tmp_path) == [
        "a/local.ts",
        "b/shared.ts",
        "b/local.ts",
    ]


def test_a_residual_member_still_walks_its_references(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/tsconfig.json": json.dumps(
                {"files": ["a.ts", "nested/n.ts"], "references": [{"path": "./ref"}]}
            ),
            "pkg/a.ts": "export const a = 1;\n",
            "pkg/nested/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/nested/n.ts": "export const n = 1;\n",
            "pkg/ref/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/ref/r.ts": "export const r = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg/nested", "pkg"]
    records = _MOD.write_plan(tmp_path, members, members)
    runs, _emitters, _pairs, configs = _plan_fields(records)
    assert any("pkg/ref" in arg for arg in runs.values())
    for config in configs:
        Path(config).unlink(missing_ok=True)
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"pkg/a.ts", "pkg/nested/n.ts", "pkg/ref/r.ts"}


def test_child_excluded_residual_document_is_kept(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["sub"]}),
            "sub/tsconfig.json": json.dumps({"include": ["*.ts"], "exclude": ["excluded.ts"]}),
            "sub/compiled.ts": "export const c = 1;\n",
            "sub/excluded.ts": "export const e = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["sub", "."]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"sub/compiled.ts", "sub/excluded.ts"}


def test_parent_files_outside_a_member_directory_are_kept(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "test"]}),
            "src/a.ts": "export const a = 1;\n",
            "src/b.ts": "export const b = 1;\n",
            "test/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.json", "include": [".", "../src"]}
            ),
            "test/a.test.ts": "export const t = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["test", "."]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"src/a.ts", "src/b.ts", "test/a.test.ts"}


def test_a_file_outside_a_member_directory_survives_a_root_residual(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/a/tsconfig.json": json.dumps({"include": ["src", "../../shared"]}),
            "packages/a/src/a.ts": "export const a = 1;\n",
            "shared/util.ts": "export const u = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["packages/a", "."]
    merged = _merged(tmp_path, members)
    assert merged["kept"]["shared/util.ts"] == "packages/a"
    assert set(merged["kept"]) == {"packages/a/src/a.ts", "shared/util.ts", "src/root.ts"}


def test_a_root_with_references_and_its_own_files_keeps_both(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"include": ["scripts"], "references": [{"path": "packages/app"}]}
            ),
            "scripts/run.ts": "export const r = 1;\n",
            "packages/app/tsconfig.json": json.dumps({"include": ["src", "../../shared"]}),
            "packages/app/src/a.ts": "export const a = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["packages/app", "."]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"scripts/run.ts", "packages/app/src/a.ts", "shared/s.ts"}


def test_sibling_spec_config_owns_only_the_files_it_parses(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["packages"]}),
            "packages/app/tsconfig.json": json.dumps(
                {"include": ["src"], "exclude": ["**/*.spec.ts"]}
            ),
            "packages/app/tsconfig.spec.json": json.dumps({"include": ["src/**/*.spec.ts"]}),
            "packages/app/src/a.ts": "export const a = 1;\n",
            "packages/app/src/a.spec.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert "packages/app" in members
    assert "packages/app/tsconfig.spec.json" in members
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"packages/app/src/a.ts", "packages/app/src/a.spec.ts"}


def test_sibling_configs_sharing_a_scope_keep_the_same_winner(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "references": [
                        {"path": "pkg/tsconfig.app.json"},
                        {"path": "pkg/tsconfig.test.json"},
                    ],
                }
            ),
            "pkg/tsconfig.app.json": json.dumps(
                {"files": ["shared.ts"], "compilerOptions": {"strict": True}}
            ),
            "pkg/tsconfig.test.json": json.dumps({"files": ["shared.ts"]}),
            "pkg/shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    full = _merged(tmp_path, members)
    assert full["kept"]["pkg/shared.ts"] == "pkg/tsconfig.app.json"
    _write(
        tmp_path,
        "pkg/tsconfig.app.json",
        json.dumps({"files": ["shared.ts"], "compilerOptions": {"strict": False}}),
    )
    head = _commit(tmp_path, "change strict")
    _members, selected, tree, _base = _selection(tmp_path, base, ["pkg/tsconfig.app.json"])
    assert selected == members
    partial = _merged(tmp_path, selected, members, tree)
    head_full = _merged(tmp_path, members, members, tree)
    assert (
        partial["kept"]["pkg/shared.ts"]
        == head_full["kept"]["pkg/shared.ts"]
        == "pkg/tsconfig.app.json"
    )
    assert head


def test_a_referenced_emitter_is_selected_through_its_members_closure(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../aa"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "aa/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "aa/src/aa.ts": "export const aa = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"]["shared.ts"] == "aa"
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "shared.ts").write_text("export const s = 2;\n")
    head = _commit(tmp_path, "touch shared")
    _members, selected, tree, _base = _selection(tmp_path, base, ["shared.ts"])
    assert selected == ["a"]
    partial = _merged(tmp_path, selected, members, tree)
    assert partial["kept"]["shared.ts"] == "aa"
    assert head


def test_a_projects_first_files_list_shrinks_membership_to_dropped_files(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"compilerOptions": {"composite": True}}),
            "a/local.ts": "export const a = 1;\n",
            "a/shared.ts": "export const s = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/local.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"compilerOptions": {"composite": True}, "files": ["local.ts"]}),
    )
    head = _commit(tmp_path, "first files list")
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == members
    head_full = _merged(tmp_path, members, members, tree)
    assert set(head_full["kept"]) == {"a/local.ts", "b/local.ts"}
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == head_full["kept"]
    assert head


def test_removing_a_file_from_an_extended_base_config_is_dropped(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"extends": "./tsconfig.base.json"}),
            "a/tsconfig.base.json": json.dumps({"files": ["a.ts", "dropped.ts"]}),
            "a/a.ts": "export const a = 1;\n",
            "a/dropped.ts": "export const d = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/b.ts": "export const b = 1;\n",
        },
    )
    _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.base.json", json.dumps({"files": ["a.ts"]}))
    head = _commit(tmp_path, "drop from base")
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.base.json"])
    assert selected == ["a", "b"]
    head_full = _merged(tmp_path, ["a", "b"], ["a", "b"], tree)
    assert set(head_full["kept"]) == {"a/a.ts", "b/b.ts"}
    assert head


def test_an_extended_base_change_selects_every_extending_project(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/tsconfig.base.json": json.dumps({"include": []}),
            "packages/a/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/a/src/a.ts": "export const a = 1;\n",
            "packages/b/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["packages/a", "packages/b", "."]
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "packages/tsconfig.base.json",
        json.dumps({"include": [], "compilerOptions": {"strict": True}}),
    )
    head = _commit(tmp_path, "change base")
    _members, selected, tree, _base = _selection(tmp_path, base, ["packages/tsconfig.base.json"])
    assert selected == members
    delta = _merged(tmp_path, selected, members, tree)
    assert {"packages/a/src/a.ts", "packages/b/src/b.ts"} <= set(delta["kept"])
    assert head


def test_a_shared_base_config_is_not_a_member(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/tsconfig.base.json": json.dumps({"compilerOptions": {"strict": False}}),
            "packages/a/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/a/src/a.ts": "export const a = 1;\n",
            "packages/b/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.base.json", "include": ["src"]}
            ),
            "packages/b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["packages/a", "packages/b", "."]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {
        "packages/a/src/a.ts",
        "packages/b/src/b.ts",
        "src/root.ts",
    }


def test_a_base_config_named_other_than_tsconfig_is_followed(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
            ),
            "packages/base.json": json.dumps({"compilerOptions": {"strict": True}}),
            "packages/app/tsconfig.json": json.dumps(
                {"extends": "../base.json", "include": ["src"]}
            ),
            "packages/app/src/a.js": "export const a = 1;\n",
            "packages/lib/tsconfig.json": json.dumps(
                {"extends": "../base.json", "include": ["src"]}
            ),
            "packages/lib/src/l.js": "export const l = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "packages/base.json",
        json.dumps({"compilerOptions": {"strict": True, "allowJs": True}}),
    )
    head = _commit(tmp_path, "allow js")
    _members, selected, tree, _base = _selection(tmp_path, base, ["packages/base.json"])
    assert selected == ["packages/app", "packages/lib"]
    delta = _merged(tmp_path, selected, members, tree)
    assert set(delta["kept"]) == {"packages/app/src/a.js", "packages/lib/src/l.js"}
    changed = tmp_path.parent / f"{tmp_path.name}-changed.txt"
    changed.write_bytes(b"packages/base.json\0")
    tree_path = tmp_path.parent / f"{tmp_path.name}-tree.json"
    _MOD.save_tree(tree, tree_path)
    rc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "has-config",
            "--changed-file-list",
            str(changed),
            "--checkout",
            str(tmp_path),
            "--tree",
            str(tree_path),
            "--",
            *members,
        ],
        capture_output=True,
    ).returncode
    assert rc == 0
    assert head


def test_an_allow_js_change_keeps_the_remaining_emitter(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {"allowJs": True},
                    "include": ["src", "../shared"],
                }
            ),
            "a/src/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {"allowJs": True},
                    "files": ["local.ts", "../shared/util.js"],
                }
            ),
            "b/local.ts": "export const b = 1;\n",
            "shared/util.js": "module.exports = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"compilerOptions": {"allowJs": False}, "include": ["src", "../shared"]}),
    )
    head = _commit(tmp_path, "allowjs off")
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a", "b"]
    head_full = _merged(tmp_path, members, members, tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert head_full["kept"]["shared/util.js"] == delta["kept"]["shared/util.js"] == "b"
    assert head


def test_a_config_dir_base_files_entry_selects_the_other_emitter(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "${configDir}/../shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    head = _commit(tmp_path, "drop shared")
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a", "b"]
    head_full = _merged(tmp_path, members, members, tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert head_full["kept"]["shared.ts"] == delta["kept"]["shared.ts"] == "b"
    assert head


def test_an_extends_change_adds_the_new_js_files(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
            ),
            "packages/app/tsconfig.base.json": json.dumps(
                {"compilerOptions": {"strict": True}, "include": ["${configDir}/src"]}
            ),
            "packages/app/tsconfig.json": json.dumps({"extends": "./tsconfig.base.json"}),
            "packages/app/src/a.ts": "export const a = 1;\n",
            "packages/app/src/other.js": "export const other = 1;\n",
            "packages/lib/tsconfig.json": json.dumps({"extends": "../app/tsconfig.base.json"}),
            "packages/lib/src/j.js": "export const j = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "packages/app/tsconfig.base.json",
        json.dumps(
            {"compilerOptions": {"strict": True, "allowJs": True}, "include": ["${configDir}/src"]}
        ),
    )
    head = _commit(tmp_path, "allow js")
    _members, selected, tree, _base = _selection(
        tmp_path, base, ["packages/app/tsconfig.base.json"]
    )
    assert selected == ["packages/app", "packages/lib"]
    delta = _merged(tmp_path, selected, members, tree)
    assert "packages/lib/src/j.js" in delta["kept"]
    assert "packages/app/src/other.js" in delta["kept"]
    assert head


def test_a_manifest_change_does_not_change_the_shared_winner(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "b/package.json": json.dumps({"name": "b"}),
            "shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"]["shared.ts"] == "a"
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "b/package.json", json.dumps({"name": "b", "version": "1.0.1"}))
    head = _commit(tmp_path, "bump")
    _members, selected, tree, _base = _selection(tmp_path, base, ["b/package.json"])
    assert selected == ["b"]
    delta = _merged(tmp_path, selected, members, tree)
    assert full["kept"]["shared.ts"] == "a"
    assert "shared.ts" not in delta["kept"]
    assert head


def test_a_mixed_window_does_not_flip_the_shared_winner(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}, {"path": "c"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "b/src/y.ts": "export const y = 1;\n",
            "c/tsconfig.json": json.dumps({"include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"]["shared/s.ts"] == "a"
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "c/tsconfig.json",
        json.dumps({"include": ["src"], "compilerOptions": {"strict": True}}),
    )
    _write(tmp_path, "b/src/y.ts", "export const y = 2;\n")
    head = _commit(tmp_path, "mixed")
    _members, selected, tree, _base = _selection(tmp_path, base, ["c/tsconfig.json", "b/src/y.ts"])
    assert selected == members
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"]["shared/s.ts"] == full["kept"]["shared/s.ts"] == "a"
    assert head


def test_filter_cli_persists_both_trees(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"compilerOptions": {"composite": True}}),
            "a/local.ts": "export const a = 1;\n",
            "a/shared.ts": "export const s = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/local.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"compilerOptions": {"composite": True}, "files": ["local.ts"]}),
    )
    _commit(tmp_path, "first files list")
    work = tmp_path.parent / f"{tmp_path.name}-work"
    work.mkdir()
    tree_path = work / "tree.json"
    base_tree_path = work / "tree.base.json"
    changed = work / "changed.txt"
    changed.write_bytes(b"a/tsconfig.json\0")
    deleted = work / "deleted.txt"
    deleted.write_bytes(b"")
    discovered = subprocess.run(
        [sys.executable, str(_SCRIPT), "discover", "--tree", str(tree_path), str(tmp_path)],
        capture_output=True,
        check=True,
    )
    assert [name for name in discovered.stdout.split(b"\0") if name] == [b"a", b"b"]
    assert tree_path.is_file()
    filtered = subprocess.run(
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
            "--base-tree",
            str(base_tree_path),
            "--tree",
            str(tree_path),
            "--checkout",
            str(tmp_path),
            "--",
            "a",
            "b",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in filtered.stdout.split(b"\0") if name] == [b"a", b"b"]
    assert base_tree_path.is_file()


def test_sibling_configs_with_a_shared_file_and_one_config_change(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "references": [
                        {"path": "pkg/tsconfig.app.json"},
                        {"path": "pkg/tsconfig.test.json"},
                    ],
                }
            ),
            "pkg/tsconfig.app.json": json.dumps(
                {"files": ["shared.ts"], "compilerOptions": {"strict": True}}
            ),
            "pkg/tsconfig.test.json": json.dumps({"files": ["shared.ts"]}),
            "pkg/shared.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"] == {"pkg/shared.ts": "pkg/tsconfig.app.json"}


def test_no_oracle_fallback_does_not_shrink_a_default_include_to_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"compilerOptions": {"composite": True}}),
            "a/local.ts": "export const a = 1;\n",
            "a/shared.ts": "export const s = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/local.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"compilerOptions": {"composite": True}, "files": ["local.ts"]}),
    )
    _commit(tmp_path, "first files list")
    work = tmp_path.parent / f"{tmp_path.name}-fallback"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"a/tsconfig.json\0")
    deleted = work / "deleted.txt"
    deleted.write_bytes(b"")
    monkeypatch.setenv("SCIP_TS_NODE", "/nonexistent-node")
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
            "a",
            "b",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"a", b"b"]


def test_a_referenced_project_in_its_own_directory_is_indexed_through_the_closure(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../b"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["a"]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"a/src/a.ts", "b/src/b.ts"}


def test_a_reference_cycle_is_walked_once_without_loss(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../b"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../a"}]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"a/src/a.ts", "b/src/b.ts"}


def test_a_referenced_config_extended_by_another_stays_a_project(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../b"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "c/tsconfig.json": json.dumps({"extends": "../b/tsconfig.json", "include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
        },
    )
    tree = _MOD.load_tree(tmp_path)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    merged = _merged(tmp_path, members, tree=tree)
    assert set(merged["kept"]) == {"a/src/a.ts", "b/src/b.ts"}


def test_a_dropped_file_still_emitted_by_a_referenced_config_is_not_deleted(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps(
                {"files": ["local.ts", "../b/p.ts"], "references": [{"path": "../b"}]}
            ),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["p.ts"]}),
            "b/p.ts": "export const p = 1;\n",
            "c/tsconfig.json": json.dumps({"extends": "../b/tsconfig.json", "include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"files": ["local.ts"], "references": [{"path": "../b"}]}),
    )
    _commit(tmp_path, "drop p from a")
    members = _MOD.discover_umbrella_projects(tmp_path)
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a"]
    merged = _merged(tmp_path, selected, members, tree)
    assert set(merged["kept"]) == {"a/local.ts", "b/p.ts"}


def test_a_source_dropped_with_a_member_reference_is_not_emitted(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "other"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../c"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "other/tsconfig.json": json.dumps({"include": ["src"]}),
            "other/src/o.ts": "export const o = 1;\n",
            "c/tsconfig.json": json.dumps({"include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path, "drop ref c")
    members = _MOD.discover_umbrella_projects(tmp_path)
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == members
    delta = _merged(tmp_path, selected, members, tree)
    assert "c/src/c.ts" not in delta["kept"]


def test_an_exclude_change_keeps_the_remaining_emitter(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts", "../a/src/a.ts"]}),
            "b/local.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"include": ["src"], "exclude": ["src/a.ts"]}),
    )
    _commit(tmp_path, "exclude a")
    members = _MOD.discover_umbrella_projects(tmp_path)
    _members, selected, tree, _base = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a", "b"]
    merged = _merged(tmp_path, selected, members, tree)
    assert merged["kept"]["a/src/a.ts"] == "b"


def test_a_persisted_tree_rebuilds_when_a_config_changes_between_steps(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/a/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/a/src/a.ts": "export const a = 1;\n",
        },
    )
    tree_path = tmp_path.parent / f"{tmp_path.name}-between-tree.json"
    subprocess.run(
        [sys.executable, str(_SCRIPT), "discover", "--tree", str(tree_path), str(tmp_path)],
        capture_output=True,
        check=True,
    )
    _write(
        tmp_path,
        "tsconfig.json",
        json.dumps({"include": ["src", "packages", "extra"]}),
    )
    _write(tmp_path, "extra/e.ts", "export const e = 1;\n")
    planned = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "plan",
            str(tmp_path),
            "--tree",
            str(tree_path),
            "--",
            ".",
        ],
        capture_output=True,
        check=True,
    )
    assert planned.stdout
    rebuilt = _MOD.read_tree_file(tree_path)
    assert rebuilt is not None
    assert "extra/e.ts" in rebuilt.entry("tsconfig.json")["fileNames"]


def test_a_source_reached_through_a_symlinked_directory_reindexes_everything(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "symlink")
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "real/src/x.ts", "export const x = 2;\n")
    _commit(tmp_path, "touch real target")
    members = _MOD.discover_umbrella_projects(tmp_path)
    _members, selected, tree, base_tree = _selection(tmp_path, base, ["real/src/x.ts"])
    assert _MOD.reindex_everything(members, ["real/src/x.ts"], tree, base_tree, tmp_path)
    assert selected == ["a"]
    full = _merged(tmp_path, members, tree=tree)
    assert full["kept"]["link/src/x.ts"] == "a"
    changed = tmp_path.parent / f"{tmp_path.name}-changed.txt"
    changed.write_bytes(b"real/src/x.ts\0")
    flag = tmp_path.parent / f"{tmp_path.name}-full"
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "filter",
            "--changed-file-list",
            str(changed),
            "--base-rev",
            base,
            "--tree",
            str(tmp_path.parent / f"{tmp_path.name}-symlink-tree.json"),
            "--full-flag",
            str(flag),
            "--checkout",
            str(tmp_path),
            "--",
            *members,
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"a"]
    assert flag.exists()


def test_two_symlinked_spellings_of_one_file_keep_one_owner(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "b/tsconfig.json": json.dumps({"include": ["../real/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "symlink")
    base = _git(tmp_path, "rev-parse", "HEAD")
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"] == {"link/src/x.ts": "a"}
    _write(tmp_path, "real/src/x.ts", "export const x = 2;\n")
    _commit(tmp_path, "touch real target")
    _members, selected, tree, _base = _selection(tmp_path, base, ["real/src/x.ts"])
    assert selected == members
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == {"link/src/x.ts": "a"}


def test_a_nested_include_umbrella_keeps_its_own_residual_document(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages/hub"}]}),
            "packages/hub/tsconfig.json": json.dumps(
                {
                    "include": ["src", "a/src", "b/src"],
                    "references": [{"path": "./a"}, {"path": "./b"}],
                }
            ),
            "packages/hub/src/own.ts": "export const o = 1;\n",
            "packages/hub/a/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/hub/a/src/a.ts": "export const a = 1;\n",
            "packages/hub/b/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/hub/b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert set(members) == {"packages/hub/a", "packages/hub/b", "packages/hub"}
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {
        "packages/hub/src/own.ts",
        "packages/hub/a/src/a.ts",
        "packages/hub/b/src/b.ts",
    }
    records = _MOD.write_plan(tmp_path, members, members)
    _runs, _emitters, _pairs, configs = _plan_fields(records)
    generated = [Path(c) for c in configs if Path(c).name.startswith(".scip-root.")]
    try:
        assert any(json.loads(path.read_text()).get("include") == [] for path in generated)
    finally:
        for path in configs:
            Path(path).unlink(missing_ok=True)


def test_a_reference_project_shared_by_two_members_runs_once(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../c"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../c"}]}),
            "b/src/b.ts": "export const b = 1;\n",
            "c/tsconfig.json": json.dumps({"include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert len(full["runs"]) == 3
    assert full["kept"] == {
        "a/src/a.ts": "a",
        "b/src/b.ts": "b",
        "c/src/c.ts": "c",
    }
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "c/src/c.ts", "export const c = 2;\n")
    _commit(tmp_path, "touch shared reference")
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["c/src/c.ts"])
    assert selected == ["a", "b"]
    partial = _merged(tmp_path, selected, members, tree)
    assert partial["kept"] == full["kept"]


def test_moving_a_source_between_members_selects_both(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/move.ts": "export const m = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a/src/move.ts").unlink()
    _write(tmp_path, "b/src/move.ts", "export const m = 2;\n")
    _commit(tmp_path, "move source between members")
    _members, selected, tree, _base_tree = _selection(
        tmp_path, base, ["a/src/move.ts", "b/src/move.ts"]
    )
    assert set(selected) == {"a", "b"}
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == {"b/src/b.ts": "b", "b/src/move.ts": "b"}


def test_a_config_dir_base_files_entry_does_not_select_unrelated_members(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}, {"path": "c"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "${configDir}/shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "a/shared.ts": "export const s = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts", "../a/shared.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "c/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "c/c.ts": "export const c = 1;\n",
        },
    )
    assert set(_MOD.discover_umbrella_projects(tmp_path)) == {"a", "b", "c"}
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    _commit(tmp_path, "drop shared from first files list")
    members, selected, _tree, _base_tree = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == members


def test_a_transitively_referenced_project_is_indexed_through_the_closure(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../b"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../c"}]}),
            "b/src/b.ts": "export const b = 1;\n",
            "c/tsconfig.json": json.dumps({"include": ["src"]}),
            "c/src/c.ts": "export const c = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["a"]
    full = _merged(tmp_path, members)
    assert len(full["runs"]) == 3
    assert full["kept"] == {
        "a/src/a.ts": "a",
        "b/src/b.ts": "b",
        "c/src/c.ts": "c",
    }
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "c/src/c.ts", "export const c = 2;\n")
    _commit(tmp_path, "touch transitive reference")
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["c/src/c.ts"])
    assert selected == ["a"]
    partial = _merged(tmp_path, selected, members, tree)
    assert partial["kept"] == full["kept"]


def test_an_unreferenced_config_does_not_steal_a_members_document(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "b"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["b"]
    tree = _MOD.load_tree(tmp_path)
    owners = _MOD.ownership_of(tree, tmp_path, members) or {}
    assert owners.get("shared/s.ts") == "b"
    assert "a" not in owners.values()
    full = _merged(tmp_path, members, tree=tree)
    assert full["kept"] == {"b/src/b.ts": "b", "shared/s.ts": "b"}
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "shared/s.ts", "export const s = 2;\n")
    _commit(tmp_path, "touch shared outside member")
    _members, selected, head_tree, _base_tree = _selection(tmp_path, base, ["shared/s.ts"])
    assert selected == ["b"]
    delta = _merged(tmp_path, selected, members, head_tree)
    assert delta["kept"] == full["kept"]


def test_a_partial_merge_keeps_the_full_member_sets_shared_winner(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    full = _merged(tmp_path, members)
    assert full["kept"]["shared/s.ts"] == "a"
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "b/src/b.ts", "export const b = 2;\n")
    _commit(tmp_path, "change b only")
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["b/src/b.ts"])
    assert selected == ["b"]
    partial = _merged(tmp_path, selected, members, tree)
    assert "shared/s.ts" not in partial["kept"]
    assert partial["kept"] == {"b/src/b.ts": "b"}


def test_an_out_of_scope_umbrella_child_does_not_flip_coverage(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/shared/s.ts": "export const s = 1;\n",
            "packages/child/tsconfig.json": json.dumps({"include": ["../shared"]}),
        },
    )
    tree = _MOD.load_tree(tmp_path)
    assert _MOD.discover_umbrella_projects(tmp_path, tree=tree) == []
    entry = tree.entry("tsconfig.json")
    assert entry is not None
    assert set(entry["fileNames"]) == {"src/root.ts", "packages/shared/s.ts"}


def test_the_base_tree_reads_a_read_only_git_directory(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"compilerOptions": {"composite": True}}),
            "a/local.ts": "export const a = 1;\n",
            "a/shared.ts": "export const s = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/local.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"compilerOptions": {"composite": True}, "files": ["local.ts"]}),
    )
    _commit(tmp_path, "first files list")
    work = tmp_path.parent / f"{tmp_path.name}-readonly"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"a/tsconfig.json\0")
    deleted = work / "deleted.txt"
    deleted.write_bytes(b"")
    saved: list[tuple[Path, int]] = []
    paths = [tmp_path / ".git", *(tmp_path / ".git").rglob("*")]
    for path in sorted(paths, key=lambda item: len(item.parts), reverse=True):
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        saved.append((path, mode))
        os.chmod(path, mode & ~0o222)
    try:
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
                "a",
                "b",
            ],
            capture_output=True,
            check=True,
        )
    finally:
        for path, mode in reversed(saved):
            os.chmod(path, mode)
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"a", b"b"]


def test_a_base_tree_that_cannot_be_built_keeps_the_full_selection(
    tmp_path: Path, compiler: str, capsys: Any
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps(
                {"include": ["*.ts"], "compilerOptions": {"strict": True}}
            ),
            "a/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/b.ts": "export const b = 1;\n",
        },
    )
    _MOD.discover_umbrella_projects(tmp_path)
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"include": ["*.ts"], "compilerOptions": {"strict": False}}),
    )
    _commit(tmp_path, "change a")
    tree = _MOD.load_tree(tmp_path)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    expanded = _MOD.expanded_config_paths(tmp_path, tree=tree)
    base_tree = _MOD.build_base_tree(tmp_path, "deadbeefdeadbeef")
    assert base_tree.fallback
    assert "could not be built" in capsys.readouterr().err
    selected = _MOD.select_projects_for_delta(
        members, ["a/tsconfig.json"], expanded, tree, tmp_path, base_tree
    )
    assert selected == ["a", "b"]
    assert "BASE tree is unavailable" in capsys.readouterr().err


def test_a_config_with_a_diagnostic_does_not_win_ownership(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps(
                {"include": ["src", "../shared"], "compilerOptions": {"bogusOption": True}}
            ),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    tree = _MOD.load_tree(tmp_path)
    assert tree.entry("a/tsconfig.json")["errors"]
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    owners = _MOD.ownership_of(tree, tmp_path, members) or {}
    assert owners["shared/s.ts"] == "b"
    assert owners["a/src/a.ts"] == "a"
    full = _merged(tmp_path, members, tree=tree)
    assert full["kept"]["shared/s.ts"] == "b"
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "shared/s.ts", "export const s = 2;\n")
    _commit(tmp_path, "touch shared")
    _members, selected, head_tree, _base_tree = _selection(tmp_path, base, ["shared/s.ts"])
    assert selected == ["b"]
    delta = _merged(tmp_path, selected, members, head_tree)
    assert delta["kept"]["shared/s.ts"] == "b"


def test_typescript_is_resolved_from_the_emitter_binary_first(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    layout = tmp_path / "node_modules"
    top = layout / "typescript"
    top.mkdir(parents=True)
    (top / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.0.2", "main": "index.js"})
    )
    (top / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    package = layout / "@sourcegraph" / "scip-typescript"
    binary = package / "dist" / "src" / "main.js"
    binary.parent.mkdir(parents=True)
    binary.write_text("module.exports = {};\n")
    (package / "package.json").write_text(
        json.dumps({"name": "@sourcegraph/scip-typescript", "version": "0.4.0"})
    )
    nested = package / "node_modules"
    nested.mkdir()
    os.symlink(Path(compiler, "typescript"), nested / "typescript")
    repo = tmp_path / "repo"
    _repo(
        repo,
        {
            "tsconfig.json": json.dumps({"include": ["src"]}),
            "src/a.ts": "export const a = 1;\n",
        },
    )
    monkeypatch.setenv("SCIP_TYPESCRIPT", str(binary))
    monkeypatch.delenv("SCIP_TS_ORACLE_TYPESCRIPT", raising=False)
    payload = _oracle(repo, None, "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"] != "7.0.2"
    assert payload["configs"][0]["fileNames"] == ["src/a.ts"]


def test_a_source_change_with_no_base_tree_keeps_the_full_selection(
    tmp_path: Path, compiler: str, capsys: Any
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    tree = _MOD.load_tree(tmp_path)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    expanded = _MOD.expanded_config_paths(tmp_path, tree=tree)
    _write(tmp_path, "a/src/a.ts", "export const a = 2;\n")
    capsys.readouterr()
    base_tree = _MOD._Tree(configs={}, fallback="the BASE tree could not be built")
    selected = _MOD.select_projects_for_delta(
        members, ["a/src/a.ts"], expanded, tree, tmp_path, base_tree
    )
    assert selected == ["a", "b"]
    assert "BASE tree is unavailable" in capsys.readouterr().err


def test_the_base_archive_keeps_a_suffix_and_symlink_present_only_at_base(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["*.mts", "*.ts", "../link/src"]}),
            "a/local.ts": "export const a = 1;\n",
            "a/only.mts": "export const m = 1;\n",
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    base = _commit(tmp_path, "base with mts and link")
    (tmp_path / "a" / "only.mts").unlink()
    (tmp_path / "link").unlink()
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["*.ts"]}))
    _commit(tmp_path, "remove mts and link")
    base_tree = _MOD.build_base_tree(tmp_path, base)
    entry = base_tree.entry("a/tsconfig.json")
    assert entry is not None
    assert "a/only.mts" in entry["fileNames"]
    assert "link/src/x.ts" in entry["fileNames"]
    tree = _MOD.load_tree(tmp_path)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    expanded = _MOD.expanded_config_paths(tmp_path, tree=tree)
    selected = _MOD.select_projects_for_delta(
        members, ["a/tsconfig.json"], expanded, tree, tmp_path, base_tree
    )
    assert selected == ["a"]


def test_the_emitter_bin_symlink_resolves_its_nested_typescript(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    layout = tmp_path / "node_modules"
    top = layout / "typescript"
    top.mkdir(parents=True)
    (top / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.0.2", "main": "index.js"})
    )
    (top / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    package = layout / "@sourcegraph" / "scip-typescript"
    binary = package / "dist" / "src" / "main.js"
    binary.parent.mkdir(parents=True)
    binary.write_text("module.exports = {};\n")
    (package / "package.json").write_text(
        json.dumps({"name": "@sourcegraph/scip-typescript", "version": "0.4.0"})
    )
    nested = package / "node_modules"
    nested.mkdir()
    os.symlink(Path(compiler, "typescript"), nested / "typescript")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    link = bin_dir / "scip-typescript"
    os.symlink("../node_modules/@sourcegraph/scip-typescript/dist/src/main.js", link)
    repo = tmp_path / "repo"
    _repo(
        repo,
        {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": "export const a = 1;\n"},
    )
    monkeypatch.setenv("SCIP_TYPESCRIPT", str(link))
    monkeypatch.delenv("SCIP_TS_ORACLE_TYPESCRIPT", raising=False)
    payload = _oracle(repo, None, "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"] != "7.0.2"
    assert payload["configs"][0]["fileNames"] == ["src/a.ts"]


def test_a_bogus_or_missing_scip_typescript_falls_back(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    layout = tmp_path / "node_modules"
    top = layout / "typescript"
    top.mkdir(parents=True)
    (top / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.0.2", "main": "index.js"})
    )
    (top / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    package = layout / "@sourcegraph" / "scip-typescript"
    package.mkdir(parents=True)
    (package / "package.json").write_text(
        json.dumps({"name": "@sourcegraph/scip-typescript", "version": "0.4.0"})
    )
    nested = package / "node_modules"
    nested.mkdir()
    os.symlink(Path(compiler, "typescript"), nested / "typescript")
    repo = tmp_path / "repo"
    _repo(
        repo,
        {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": "export const a = 1;\n"},
    )
    bogus = tmp_path / "bogus-scip-typescript"
    bogus.write_text("#!/bin/sh\n")
    monkeypatch.setenv("SCIP_TS_ORACLE_TYPESCRIPT", str(layout))
    for value in (str(bogus), str(tmp_path / "missing-scip-typescript")):
        monkeypatch.setenv("SCIP_TYPESCRIPT", value)
        payload = _oracle(repo, None, "tsconfig.json")
        assert payload["fallback"] is None
        assert payload["typescript"] != "7.0.2"
        assert payload["configs"][0]["fileNames"] == ["src/a.ts"]


def test_an_error_state_flip_between_base_and_head_selects_both_owners(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src", "../shared"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps(
                {"include": ["src", "../shared"], "compilerOptions": {"bogusOption": True}}
            ),
            "b/src/b.ts": "export const b = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "a/tsconfig.json",
        json.dumps({"include": ["src", "../shared"], "compilerOptions": {"bogusOption": True}}),
    )
    _write(tmp_path, "b/tsconfig.json", json.dumps({"include": ["src", "../shared"]}))
    _write(tmp_path, "shared/s.ts", "export const s = 2;\n")
    _commit(tmp_path, "head: a errored, b clean")
    tree = _MOD.load_tree(tmp_path)
    base_tree = _MOD.build_base_tree(tmp_path, base)
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    base_owners = _MOD.ownership_of(base_tree, tmp_path, members) or {}
    head_owners = _MOD.ownership_of(tree, tmp_path, members) or {}
    assert base_owners["shared/s.ts"] == "a"
    assert head_owners["shared/s.ts"] == "b"
    expanded = _MOD.expanded_config_paths(tmp_path, tree=tree)
    selected = _MOD.select_projects_for_delta(
        members, ["shared/s.ts"], expanded, tree, tmp_path, base_tree
    )
    assert selected == ["a", "b"]
    full = _merged(tmp_path, members, tree=tree)
    assert full["kept"]["shared/s.ts"] == "b"
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"]["shared/s.ts"] == "b"


def test_a_nested_only_pnpm_workspace_file_does_not_break_the_base_archive(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "examples/pnpm-workspace.yaml": "packages: []\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    base_tree = _MOD.build_base_tree(tmp_path, base)
    assert not base_tree.fallback
    entry = base_tree.entry("a/tsconfig.json")
    assert entry is not None
    assert entry["fileNames"] == ["a/src/a.ts"]


def test_the_base_archive_is_read_to_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git pads an archive past the end marker the tar reader stops at. Closing the pipe
    there kills git with SIGPIPE when it has not written the padding yet, and the delta
    would reindex every member. The stand-in writes more padding than a pipe holds."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.ts").write_text("export const a = 1;\n")
    real = shutil.which("git")
    assert real is not None
    for args in (
        ("init", "-q"),
        ("add", "-A"),
        ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"),
    ):
        subprocess.run([real, "-C", str(repo), *args], check=True)
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(
        f'#!/bin/sh\n"{real}" "$@" || exit\n'
        'case " $* " in *" archive "*) exec head -c 1000000 /dev/zero ;; esac\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "out"
    out.mkdir()
    assert _MOD._extract_base_archive(repo, "HEAD", out) == (True, "")
    assert (out / "a.ts").is_file()


def test_the_base_archive_skips_unsafe_links_and_keeps_other_files(
    tmp_path: Path, compiler: str, capsys: Any
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
        },
    )
    (tmp_path / "links").mkdir()
    os.symlink("/etc/hostname", tmp_path / "links" / "abs.ts")
    os.symlink("../../outside", tmp_path / "links" / "up.ts")
    base = _commit(tmp_path, "base with unsafe links")
    base_tree = _MOD.build_base_tree(tmp_path, base)
    err = capsys.readouterr().err
    assert "abs.ts" in err and "up.ts" in err
    assert not base_tree.fallback
    entry = base_tree.entry("a/tsconfig.json")
    assert entry is not None
    assert entry["fileNames"] == ["a/src/a.ts"]


def test_a_non_package_scip_typescript_wrapper_falls_through(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    layout = tmp_path / "node_modules"
    top = layout / "typescript"
    top.mkdir(parents=True)
    (top / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "7.0.2", "main": "index.js"})
    )
    (top / "index.js").write_text("module.exports = {version: '7.0.2'};\n")
    package = layout / "@sourcegraph" / "scip-typescript"
    package.mkdir(parents=True)
    (package / "package.json").write_text(
        json.dumps({"name": "@sourcegraph/scip-typescript", "version": "0.4.0"})
    )
    nested = package / "node_modules"
    nested.mkdir()
    os.symlink(Path(compiler, "typescript"), nested / "typescript")
    wrapper_dir = tmp_path / "wrapper"
    (wrapper_dir / "bin").mkdir(parents=True)
    wrapper = wrapper_dir / "bin" / "scip-typescript.js"
    wrapper.write_text("module.exports = {};\n")
    fake = wrapper_dir / "node_modules" / "typescript"
    fake.mkdir(parents=True)
    (fake / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "9.9.9", "main": "index.js"})
    )
    (fake / "index.js").write_text(
        "module.exports = {version: '9.9.9', "
        "readConfigFile() { throw new Error('fake'); }, "
        "parseJsonConfigFileContent() { throw new Error('fake'); }, "
        "getParsedCommandLineOfConfigFile() {}, "
        "flattenDiagnosticMessageText() { return ''; }};\n"
    )
    repo = tmp_path / "repo"
    _repo(
        repo,
        {"tsconfig.json": json.dumps({"include": ["src"]}), "src/a.ts": "export const a = 1;\n"},
    )
    monkeypatch.setenv("SCIP_TYPESCRIPT", str(wrapper))
    monkeypatch.setenv("SCIP_TS_ORACLE_TYPESCRIPT", str(layout))
    payload = _oracle(repo, None, "tsconfig.json")
    assert payload["fallback"] is None
    assert payload["typescript"] != "9.9.9"
    assert payload["configs"][0]["fileNames"] == ["src/a.ts"]


def test_a_covered_umbrella_walks_its_own_references(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/tsconfig.json": json.dumps(
                {"include": ["app"], "references": [{"path": "./ref"}]}
            ),
            "pkg/app/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/app/a.ts": "export const a = 1;\n",
            "pkg/ref/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/ref/r.ts": "export const r = 1;\n",
        },
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg/app", "pkg/ref"]
    merged = _merged(tmp_path, members)
    assert set(merged["kept"]) == {"pkg/app/a.ts", "pkg/ref/r.ts"}


def test_a_residual_manifest_change_selects_only_its_member(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/tsconfig.json": json.dumps({"include": ["src", "child"]}),
            "pkg/src/r.ts": "export const r = 1;\n",
            "pkg/child/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/child/c.ts": "export const c = 1;\n",
            "pkg/package.json": json.dumps({"name": "pkg"}),
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "pkg/package.json", json.dumps({"name": "pkg", "version": "1.0.1"}))
    _commit(tmp_path, "bump pkg manifest")
    members, selected, tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert members == ["pkg/child", "pkg"]
    assert selected == ["pkg"]
    full = _merged(tmp_path, members, tree=tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert full["kept"]["pkg/src/r.ts"] == delta["kept"]["pkg/src/r.ts"] == "pkg"


def test_dropping_a_non_typescript_file_selects_its_member(tmp_path: Path, compiler: str) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../worker.py"]}),
            "a/local.ts": "export const a = 1;\n",
            "worker.py": "print('live')\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))
    _commit(tmp_path, "drop non-ts from files")
    _members, selected, _tree, _base_tree = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == ["a"]


def test_an_edit_to_a_referenced_projects_extended_base_reindexes_every_member(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../aa"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "aa/tsconfig.json": json.dumps({"extends": "./tsconfig.base.json"}),
            "aa/tsconfig.base.json": json.dumps({"files": ["x.ts"]}),
            "aa/x.ts": "export const x = 1;\n",
            "aa/y.ts": "export const y = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "aa/tsconfig.base.json",
        json.dumps({"files": ["x.ts", "y.ts"]}),
    )
    _commit(tmp_path, "grow referenced base files")
    members, selected, tree, _base_tree = _selection(tmp_path, base, ["aa/tsconfig.base.json"])
    assert selected == members
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"]["aa/y.ts"] == "aa"


def test_a_config_that_changes_the_winning_emitter_selects_the_new_owner(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../aa"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "aa/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "aa/src/aa.ts": "export const aa = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared.ts": "export const s = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tsconfig.json", json.dumps({"include": ["src"]}))
    _commit(tmp_path, "drop reference to aa")
    members, selected, tree, _base_tree = _selection(tmp_path, base, ["a/tsconfig.json"])
    assert selected == members
    full = _merged(tmp_path, members, tree=tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert full["kept"]["shared.ts"] == delta["kept"]["shared.ts"] == "b"


def test_a_generated_member_selects_a_source_edit_in_its_directory(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "app"}, {"path": "plug"}]}
            ),
            "app/tsconfig.json": json.dumps({"include": ["src"]}),
            "app/src/a.ts": "export const a = 1;\n",
            "plug/a.js": "module.exports = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "plug/a.js", "module.exports = 2;\n")
    _commit(tmp_path, "edit generated member source")
    members, selected, _tree, _base_tree = _selection(tmp_path, base, ["plug/a.js"])
    assert members == ["app", "plug"]
    assert selected == ["plug"]


def _diff_change_shared_manifest(root: Path) -> None:
    _write(root, "b/package.json", json.dumps({"name": "b", "type": "module"}))


def _diff_change_extended_base(root: Path) -> None:
    _write(root, "aa/tsconfig.base.json", json.dumps({"files": ["x.ts", "y.ts"]}))


def _diff_change_covered_root_manifest(root: Path) -> None:
    _write(root, "package.json", json.dumps({"name": "root", "version": "1.0.1"}))


def _diff_change_generated_source(root: Path) -> None:
    _write(root, "plug/a.js", "module.exports = 2;\n")


def _diff_change_delete_symlink_target(root: Path) -> None:
    (root / "real" / "src" / "x.ts").unlink()


def _diff_change_retained_non_ts(root: Path) -> None:
    _write(root, "a/tsconfig.json", json.dumps({"files": ["local.ts"]}))


def _diff_change_remove_reference(root: Path) -> None:
    _write(root, "a/tsconfig.json", json.dumps({"include": ["src"]}))


def _diff_change_symlink_spelling(root: Path) -> None:
    _write(root, "link/src/x.ts", "export const x = 2;\n")


_DIFF_SHAPES: list[dict[str, Any]] = [
    {
        "id": "two_members_shared_file",
        "files": {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"files": ["local.ts", "../shared.ts"]}),
            "b/local.ts": "export const b = 1;\n",
            "b/package.json": json.dumps({"name": "b"}),
            "shared.ts": "export const s = 1;\n",
        },
        "change": _diff_change_shared_manifest,
        "changed": ["b/package.json"],
    },
    {
        "id": "referenced_project_extended_base",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../aa"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "aa/tsconfig.json": json.dumps({"extends": "./tsconfig.base.json"}),
            "aa/tsconfig.base.json": json.dumps({"files": ["x.ts"]}),
            "aa/x.ts": "export const x = 1;\n",
            "aa/y.ts": "export const y = 1;\n",
        },
        "change": _diff_change_extended_base,
        "changed": ["aa/tsconfig.base.json"],
    },
    {
        "id": "covered_umbrella_nested_reference",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "package.json": json.dumps({"name": "root"}),
            "pkg/tsconfig.json": json.dumps(
                {"include": ["app"], "references": [{"path": "./ref"}]}
            ),
            "pkg/app/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/app/a.ts": "export const a = 1;\n",
            "pkg/ref/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/ref/r.ts": "export const r = 1;\n",
        },
        "change": _diff_change_covered_root_manifest,
        "changed": ["package.json"],
    },
    {
        "id": "generated_no_tsconfig_member",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "plug"}]}),
            "plug/a.js": "module.exports = 1;\n",
        },
        "change": _diff_change_generated_source,
        "changed": ["plug/a.js"],
    },
    {
        "id": "symlinked_directory_file_deleted",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
        "symlinks": [("link", "real")],
        "change": _diff_change_delete_symlink_target,
        "changed": [],
        "deleted": ["real/src/x.ts"],
    },
    {
        "id": "non_typescript_file_retained",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"files": ["local.ts", "../worker.py"]}),
            "a/local.ts": "export const a = 1;\n",
            "worker.py": "print('live')\n",
        },
        "change": _diff_change_retained_non_ts,
        "changed": ["a/tsconfig.json"],
    },
    {
        "id": "reference_removed_winner_flip",
        "files": {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"], "references": [{"path": "../aa"}]}),
            "a/src/a.ts": "export const a = 1;\n",
            "aa/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "aa/src/aa.ts": "export const aa = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src", "../shared.ts"]}),
            "b/src/b.ts": "export const b = 1;\n",
            "shared.ts": "export const s = 1;\n",
        },
        "change": _diff_change_remove_reference,
        "changed": ["a/tsconfig.json"],
    },
    {
        "id": "symlink_spelling_source_edit",
        "files": {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
        "symlinks": [("link", "real")],
        "change": _diff_change_symlink_spelling,
        "changed": ["real/src/x.ts"],
        "aliased": ["link/src/x.ts"],
    },
]


def _diff_prepare_targets(root: Path, members: list[str]) -> tuple[dict[str, str], list[Path]]:
    targets: dict[str, str] = {}
    cleanup: list[Path] = []
    for member in members:
        if not _MOD._is_generated_member(member, root):
            targets[member] = member
            continue
        directory = root / member
        config = directory / "tsconfig.scip.json"
        config.write_text(
            json.dumps(
                {
                    "compilerOptions": {
                        "allowJs": True,
                        "checkJs": False,
                        "noEmit": True,
                        "target": "es2022",
                        "module": "nodenext",
                        "moduleResolution": "nodenext",
                        "skipLibCheck": True,
                    },
                    "include": [
                        "**/*.ts",
                        "**/*.tsx",
                        "**/*.mts",
                        "**/*.cts",
                        "**/*.js",
                        "**/*.jsx",
                        "**/*.mjs",
                        "**/*.cjs",
                    ],
                    "exclude": ["node_modules"],
                }
            )
            + "\n"
        )
        cleanup.append(config)
        package = directory / "package.json"
        if not package.exists():
            package.write_text(
                json.dumps(
                    {
                        "name": f"scip-{member.replace('/', '-')}",
                        "version": "0.0.0",
                        "private": True,
                    }
                )
                + "\n"
            )
            cleanup.append(package)
        targets[member] = f"{member}/tsconfig.scip.json"
    return targets, cleanup


@pytest.mark.parametrize("shape", _DIFF_SHAPES, ids=lambda shape: shape["id"])
def test_delta_and_full_pass_agree_on_the_same_compiled_tree(
    tmp_path: Path, compiler: str, shape: dict[str, Any]
) -> None:
    _repo(tmp_path, shape["files"])
    for rel, target in shape.get("symlinks", []):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, tmp_path / rel)
    if shape.get("symlinks"):
        base = _commit(tmp_path, "base tree")
    else:
        base = _git(tmp_path, "rev-parse", "HEAD")
    shape["change"](tmp_path)
    _commit(tmp_path, shape["id"])
    tree = _MOD.load_tree(tmp_path)
    base_tree = _MOD.build_base_tree(tmp_path, base)
    assert base_tree.fallback is None
    members = _MOD.discover_umbrella_projects(tmp_path, tree=tree)
    deleted = list(shape.get("deleted", []))
    changed = list(shape["changed"]) + deleted
    selected = _MOD.select_projects_for_delta(
        members,
        changed,
        _MOD.expanded_config_paths(tmp_path, tree=tree),
        tree,
        tmp_path,
        base_tree,
    )
    assert selected == members
    targets, cleanup = _diff_prepare_targets(tmp_path, members)
    try:
        full = _merged(tmp_path, [targets[m] for m in members], known=members, tree=tree)
        delta = _merged(tmp_path, [targets[m] for m in selected], known=members, tree=tree)
    finally:
        for path in cleanup:
            path.unlink(missing_ok=True)
    assert delta["kept"] == full["kept"]
    if shape["id"] == "symlinked_directory_file_deleted":
        assert full["kept"] == {}
    else:
        assert full["kept"]
    if shape["id"] == "generated_no_tsconfig_member":
        assert "plug/a.js" in full["kept"]


def _resolve_package_import(root: Path, compiler: str, importer: str, specifier: str) -> str:
    node = shutil.which("node")
    assert node
    script = (
        "const path=require('path');"
        "const ts=require(path.join(process.argv[1], 'typescript'));"
        "const root=process.argv[2];"
        "const cfg=path.join(root, 'pkg/app/tsconfig.json');"
        "const read=ts.readConfigFile(cfg, ts.sys.readFile);"
        "const parsed=ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(cfg));"
        "const res=ts.resolveModuleName(process.argv[3], path.join(root, process.argv[4]),"
        " parsed.options, ts.sys);"
        "process.stdout.write(res.resolvedModule ?"
        " path.relative(root, res.resolvedModule.resolvedFileName).split(path.sep).join('/') : 'UNRESOLVED');"
    )
    proc = subprocess.run(
        [node, "-e", script, compiler, str(root), specifier, importer],
        capture_output=True,
        check=True,
        text=True,
    )
    return proc.stdout.strip()


def test_an_enclosing_package_manifest_edit_selects_its_member_users(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/package.json": json.dumps(
                {
                    "name": "pkg",
                    "type": "module",
                    "imports": {"#shared": "./app/one.js"},
                }
            ),
            "pkg/tsconfig.json": json.dumps(
                {"include": ["app"], "references": [{"path": "./ref"}]}
            ),
            "pkg/app/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "module": "NodeNext",
                        "moduleResolution": "NodeNext",
                    },
                    "include": ["*.ts"],
                }
            ),
            "pkg/app/a.ts": 'import { value } from "#shared";\nexport const a = value;\n',
            "pkg/app/one.ts": "export const value = 1;\n",
            "pkg/app/two.ts": "export const value = 2;\n",
            "pkg/ref/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/ref/r.ts": "export const r = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "pkg/package.json",
        json.dumps(
            {
                "name": "pkg",
                "type": "module",
                "imports": {"#shared": "./app/two.js"},
            }
        ),
    )
    _commit(tmp_path, "switch #shared target")
    assert _resolve_package_import(tmp_path, compiler, "pkg/app/a.ts", "#shared") == (
        "pkg/app/two.ts"
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg/app", "pkg/ref"]
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert selected == members
    full = _merged(tmp_path, members, tree=tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == full["kept"]


def test_a_deleted_enclosing_package_manifest_selects_its_base_member_users(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/package.json": json.dumps(
                {
                    "name": "pkg",
                    "type": "module",
                    "imports": {"#shared": "./app/one.js"},
                }
            ),
            "pkg/tsconfig.json": json.dumps(
                {"include": ["app"], "references": [{"path": "./ref"}]}
            ),
            "pkg/app/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "module": "NodeNext",
                        "moduleResolution": "NodeNext",
                    },
                    "include": ["*.ts"],
                }
            ),
            "pkg/app/a.ts": 'import { value } from "#shared";\nexport const a = value;\n',
            "pkg/app/one.ts": "export const value = 1;\n",
            "pkg/app/two.ts": "export const value = 2;\n",
            "pkg/ref/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "pkg/ref/r.ts": "export const r = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "pkg" / "package.json").unlink()
    _commit(tmp_path, "delete the enclosing manifest")
    assert _resolve_package_import(tmp_path, compiler, "pkg/app/a.ts", "#shared") == "UNRESOLVED"
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg/app", "pkg/ref"]
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert selected == members
    full = _merged(tmp_path, members, tree=tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == full["kept"]


def _resolve_manifest_import(
    root: Path, compiler: str, config_rel: str, importer: str, specifier: str
) -> str:
    node = shutil.which("node")
    assert node
    script = (
        "const path=require('path');"
        "const ts=require(path.join(process.argv[1], 'typescript'));"
        "const root=process.argv[2];"
        "const cfg=path.join(root, process.argv[3]);"
        "const read=ts.readConfigFile(cfg, ts.sys.readFile);"
        "const parsed=ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(cfg));"
        "const res=ts.resolveModuleName(process.argv[4], path.join(root, process.argv[5]),"
        " parsed.options, ts.sys);"
        "process.stdout.write(res.resolvedModule ?"
        " path.relative(root, res.resolvedModule.resolvedFileName).split(path.sep).join('/') : 'UNRESOLVED');"
    )
    proc = subprocess.run(
        [node, "-e", script, compiler, str(root), config_rel, specifier, importer],
        capture_output=True,
        check=True,
        text=True,
    )
    return proc.stdout.strip()


def test_a_resolution_manifest_edit_selects_a_nested_member_that_uses_it(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "pkg"}]}),
            "pkg/package.json": json.dumps(
                {
                    "name": "pkg",
                    "type": "module",
                    "imports": {"#shared": "./sub/one.js"},
                }
            ),
            "pkg/tsconfig.json": json.dumps({"include": ["src", "sub"]}),
            "pkg/src/r.ts": "export const r = 1;\n",
            "pkg/sub/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "module": "NodeNext",
                        "moduleResolution": "NodeNext",
                    },
                    "include": ["*.ts"],
                }
            ),
            "pkg/sub/a.ts": 'import { value } from "#shared";\nexport const a = value;\n',
            "pkg/sub/one.ts": "export const value = 1;\n",
            "pkg/sub/two.ts": "export const value = 2;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(
        tmp_path,
        "pkg/package.json",
        json.dumps(
            {
                "name": "pkg",
                "type": "module",
                "imports": {"#shared": "./sub/two.js"},
            }
        ),
    )
    _commit(tmp_path, "switch #shared target under nested member")
    assert (
        _resolve_manifest_import(
            tmp_path, compiler, "pkg/sub/tsconfig.json", "pkg/sub/a.ts", "#shared"
        )
        == "pkg/sub/two.ts"
    )
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["pkg/sub", "pkg"]
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert selected == members
    full = _merged(tmp_path, members, tree=tree)
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == full["kept"]


def test_an_explicit_project_without_a_root_config_gets_base_reachability(
    tmp_path: Path, compiler: str
) -> None:
    _repo(
        tmp_path,
        {
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    base = _commit(tmp_path, "base explicit project")
    (tmp_path / "real" / "src" / "x.ts").unlink()
    _commit(tmp_path, "delete real target")
    work = tmp_path.parent / f"{tmp_path.name}-explicit"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"")
    deleted = work / "deleted.txt"
    deleted.write_bytes(b"real/src/x.ts\0")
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
            "--full-flag",
            str(work / "full"),
            "--checkout",
            str(tmp_path),
            "--",
            "a",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"a"]
    assert (work / "full").exists()


def test_an_explicit_root_project_without_tsconfig_selects_its_source_edit(
    tmp_path: Path, compiler: str
) -> None:
    _repo(tmp_path, {"a.js": "module.exports = 1;\n"})
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a.js", "module.exports = 2;\n")
    _commit(tmp_path, "edit js in root")
    work = tmp_path.parent / f"{tmp_path.name}-root-js"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"a.js\0")
    deleted = work / "deleted.txt"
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
            "--base-rev",
            base,
            "--checkout",
            str(tmp_path),
            "--",
            ".",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"."]


# --- wave 6 tests (findings A-G) -------------------------------------------


def _link_owner_repo(tmp_path: Path) -> str:
    """`a` compiles `local.ts` and `../link/src`, `b` compiles `../real/src`,
    and `link` is a tracked symlink to `real` — two spellings of one file."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["local.ts", "../link/src"]}),
            "a/local.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["../real/src"]}),
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "symlink")
    return _git(tmp_path, "rev-parse", "HEAD")


def _run_filter(
    tmp_path: Path,
    work: Path,
    base: str,
    changed: bytes,
    deleted: bytes,
    projects: list[str],
) -> tuple[list[str], bool]:
    """The CLI's selection and whether it asked for the full-run path."""
    work.mkdir(exist_ok=True)
    changed_file = work / "changed.txt"
    changed_file.write_bytes(changed)
    deleted_file = work / "deleted.txt"
    deleted_file.write_bytes(deleted)
    flag = work / "full"
    argv = [
        sys.executable,
        str(_SCRIPT),
        "filter",
        "--changed-file-list",
        str(changed_file),
        "--deleted-file-list",
        str(deleted_file),
        "--base-rev",
        base,
        "--checkout",
        str(tmp_path),
        "--full-flag",
        str(flag),
    ]
    proc = subprocess.run(argv + ["--", *projects], capture_output=True, check=True)
    names = [name.decode() for name in proc.stdout.split(b"\0") if name]
    return names, flag.exists()


def test_deleting_the_link_spelling_selects_the_new_winning_project(
    tmp_path: Path, compiler: str
) -> None:
    """Finding A (P1 4986790003): deleting only `link` moves the winner from
    `a` (which compiled `link/src/x.ts`) to `b` (which compiles
    `real/src/x.ts`). The old owner's emitted spelling retires and the new
    owner is selected: a symlink in the window reindexes every member through
    the full-run path, which retires the emitted spelling."""
    base = _link_owner_repo(tmp_path)
    (tmp_path / "link").unlink()
    _commit(tmp_path, "delete link")
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["a", "b"]
    work = tmp_path.parent / f"{tmp_path.name}-link-owner"
    selected, full_pass = _run_filter(tmp_path, work, base, b"", b"link\0", members)
    assert selected == ["a", "b"]
    assert full_pass
    tree = _MOD.load_tree(tmp_path)
    full = _merged(tmp_path, members, tree=tree)
    assert full["kept"]["real/src/x.ts"] == "b"
    delta = _merged(tmp_path, selected, members, tree)
    assert delta["kept"] == full["kept"]


def test_retargeting_the_link_selects_its_new_owner(tmp_path: Path, compiler: str) -> None:
    """Finding A's second spelling: retargeting `link` to a second tracked
    directory with different contents must select the member that now
    compiles through the link; the full-run path retires the old emitted spelling."""
    base = _link_owner_repo(tmp_path)
    _write(tmp_path, "other/src/y.ts", "export const y = 1;\n")
    (tmp_path / "link").unlink()
    os.symlink("other", tmp_path / "link")
    _commit(tmp_path, "retarget link")
    members = _MOD.discover_umbrella_projects(tmp_path)
    work = tmp_path.parent / f"{tmp_path.name}-link-retarget"
    selected, full_pass = _run_filter(tmp_path, work, base, b"link\0other/src/y.ts\0", b"", members)
    assert "a" in selected
    assert full_pass


def test_a_failed_member_retires_no_document_through_another_spelling(
    tmp_path: Path, compiler: str
) -> None:
    """Finding B (P1 4986790004): `a` compiles `link/src/x.ts` while `b`
    compiles `y.ts`. With `a`'s indexer failing, the failed list must carry
    the emitted spelling `link/src/x.ts` too, or a full pass retires that
    live document."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/y.ts": "export const y = 1;\n",
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "symlink")
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["a", "b"]
    # The Git candidate list holds the real spelling only: a symlink is one
    # tracked name, and `link/src/x.ts` is not a path the commit holds.
    candidates = ["real/src/x.ts", "b/src/y.ts"]
    failed = _MERGE.failed_paths(candidates, set(), tmp_path)
    assert "real/src/x.ts" in failed
    assert "link/src/x.ts" in failed


def _manifest_outside_fixture(root: Path) -> str:
    """Finding C's fixture: `a` (NodeNext) compiles `../pkg/sub/*.ts`, and
    `pkg/package.json` carries the `#shared` import map — outside `a`'s
    directory, above neither member's scope."""
    _repo(
        root,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "module": "NodeNext",
                        "moduleResolution": "NodeNext",
                    },
                    "include": ["../pkg/sub/*.ts"],
                }
            ),
            "pkg/package.json": json.dumps(
                {"name": "pkg", "type": "module", "imports": {"#shared": "./sub/one.js"}}
            ),
            "pkg/sub/a.ts": 'import { value } from "#shared";\nexport const a = value;\n',
            "pkg/sub/one.ts": "export const value = 1;\n",
            "pkg/sub/two.ts": "export const value = 2;\n",
        },
    )
    return _git(root, "rev-parse", "HEAD")


def test_a_manifest_change_outside_the_config_dir_selects_the_compiling_member(
    tmp_path: Path, compiler: str
) -> None:
    """Finding C (P1 4986790008): `pkg/package.json` is the nearest manifest
    of the sources `a` compiles, though it sits outside `a`'s directory. A
    `#shared` switch flips `pkg/sub/a.ts` from `one.ts` to `two.ts`; the
    nearest manifest of each compiled source is checked on both revisions so
    `a` is reindexed."""
    base = _manifest_outside_fixture(tmp_path)
    _write(
        tmp_path,
        "pkg/package.json",
        json.dumps({"name": "pkg", "type": "module", "imports": {"#shared": "./sub/two.js"}}),
    )
    _commit(tmp_path, "switch #shared target")
    assert _resolve_manifest_import(
        tmp_path, compiler, "a/tsconfig.json", "pkg/sub/a.ts", "#shared"
    ) == ("pkg/sub/two.ts")
    members = _MOD.discover_umbrella_projects(tmp_path)
    assert members == ["a"]
    _members, selected, tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert selected == ["a"]


def test_a_deleted_manifest_outside_the_config_dir_selects_the_compiling_member(
    tmp_path: Path, compiler: str
) -> None:
    """Finding C's BASE side: deleting that manifest leaves `#shared`
    unresolved for `pkg/sub/a.ts`; the BASE nearest-manifest walk still names
    the member that compiled it."""
    base = _manifest_outside_fixture(tmp_path)
    (tmp_path / "pkg" / "package.json").unlink()
    _commit(tmp_path, "delete the manifest")
    assert _resolve_manifest_import(
        tmp_path, compiler, "a/tsconfig.json", "pkg/sub/a.ts", "#shared"
    ) == ("UNRESOLVED")
    _members, selected, _tree, _base_tree = _selection(tmp_path, base, ["pkg/package.json"])
    assert selected == ["a"]


def test_an_explicit_list_on_both_sides_survives_base_discovery(
    tmp_path: Path, compiler: str
) -> None:
    """Finding D (P2 4986790010): the root solution references only `b`,
    while the caller explicitly names `a`. After deleting `real/src/x.ts`,
    BASE discovery substitutes `b` for `a`; the explicit list must be used on
    both sides, so `a` is selected and `link/src/x.ts` retires."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "b"}]}),
            "a/tsconfig.json": json.dumps({"include": ["../link/src"]}),
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/y.ts": "export const y = 1;\n",
            "real/src/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    base = _commit(tmp_path, "base explicit list")
    (tmp_path / "real" / "src" / "x.ts").unlink()
    _commit(tmp_path, "delete real target")
    assert _MOD.discover_umbrella_projects(tmp_path) == ["b"]
    work = tmp_path.parent / f"{tmp_path.name}-explicit-both"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"")
    deleted = work / "deleted.txt"
    deleted.write_bytes(b"real/src/x.ts\0")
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
            "--base-tree",
            str(work / "tree.base.json"),
            "--full-flag",
            str(work / "full"),
            "--checkout",
            str(tmp_path),
            "--",
            "a",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"a"]
    assert (work / "full").exists()


def test_an_explicit_config_file_selects_its_member_on_a_source_edit(
    tmp_path: Path, compiler: str
) -> None:
    """Finding E (P2 4986790012): `SCIP_TS_PROJECTS=app/build.json` with no
    other config. The compiler lists `app/src/x.ts` and the full pass runs
    `app/build.json`; editing just `x.ts` must select that member — both
    oracle trees are seeded with the explicit config even though no tsconfig
    references it."""
    _repo(
        tmp_path,
        {
            "app/build.json": json.dumps({"include": ["src"]}),
            "app/src/x.ts": "export const x = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "app/src/x.ts", "export const x = 2;\n")
    _commit(tmp_path, "edit the only source")
    work = tmp_path.parent / f"{tmp_path.name}-explicit-config"
    work.mkdir()
    changed = work / "changed.txt"
    changed.write_bytes(b"app/src/x.ts\0")
    deleted = work / "deleted.txt"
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
            "--base-rev",
            base,
            "--base-tree",
            str(work / "tree.base.json"),
            "--tree",
            str(work / "tree.json"),
            "--checkout",
            str(tmp_path),
            "--",
            "app/build.json",
        ],
        capture_output=True,
        check=True,
    )
    assert [name for name in proc.stdout.split(b"\0") if name] == [b"app/build.json"]
    head_tree = _MOD.read_tree_file(work / "tree.json")
    base_tree = _MOD.read_tree_file(work / "tree.base.json")
    assert head_tree is not None and not head_tree.fallback
    assert base_tree is not None and not base_tree.fallback
    for tree in (head_tree, base_tree):
        entry = tree.entry("app/build.json")
        assert entry is not None and entry["parsed"]
        assert "app/src/x.ts" in entry["fileNames"]


def test_the_generated_root_selects_its_source_edit_for_both_root_spellings(
    tmp_path: Path, compiler: str
) -> None:
    """Finding F (P2 4986790014): `./` and `.` name the same generated root
    member; `posix_path` stripped the whole `./` argument, so `./` matched no
    member and the root's own edit ran no indexer."""
    assert _MOD.posix_path("./") == "."
    assert _MOD.project_scope("./") == "."
    assert _MOD.project_identity("./") == "."
    assert _MOD._member_config("./") == "tsconfig.json"
    assert _MOD._member_stop_config("./") == "tsconfig.json"
    _repo(tmp_path, {"a.js": "module.exports = 1;\n"})
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a.js", "module.exports = 2;\n")
    _commit(tmp_path, "edit js in root")
    assert _MOD._is_generated_member("./", tmp_path) is True
    for spelling in (".", "./"):
        work = tmp_path.parent / f"{tmp_path.name}-root-{spelling.replace('/', '_')}"
        work.mkdir()
        changed = work / "changed.txt"
        changed.write_bytes(b"a.js\0")
        deleted = work / "deleted.txt"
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
                "--base-rev",
                base,
                "--checkout",
                str(tmp_path),
                "--",
                spelling,
            ],
            capture_output=True,
            check=True,
        )
        assert [name for name in proc.stdout.split(b"\0") if name] == [b"."], spelling


def test_plan_lookup_survives_a_symlinked_checkout(tmp_path: Path, compiler: str) -> None:
    """Finding G (Cursor Medium 4986793340): `_checkout_rel` resolved the
    config path and called `relative_to` on the unresolved checkout. Under a
    symlinked checkout (macOS `/tmp`, a linked workdir) that raised, the
    lookup returned an absolute path the oracle tree does not key, and a
    covered umbrella was planned as a full project."""
    root = tmp_path / "realroot"
    root.mkdir()
    _repo(
        root,
        {
            "tsconfig.json": json.dumps({"include": ["src", "packages"]}),
            "src/root.ts": "export const r = 1;\n",
            "packages/child/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/child/src/c.ts": "export const c = 1;\n",
        },
    )
    link = tmp_path / "linkroot"
    link.symlink_to(root, target_is_directory=True)
    tree = _MOD.load_tree(link)
    members = _MOD.discover_umbrella_projects(link, tree=tree)
    assert members == ["packages/child", "."]
    runs, _pairs = _MOD.plan_project_runs(link, members, members, tree)
    root_runs = [run for run in runs if run.target == "."]
    assert root_runs and root_runs[0].residual_files == ("src/root.ts",)
    configs = {_MOD._checkout_rel(link, run.config) for run in runs}
    assert all(not config.startswith("/") for config in configs)
    assert "packages/child/tsconfig.json" in configs


# --- wave 7: two coarse rules ----------------------------------------------


def test_retargeting_a_link_to_a_same_layout_tree_reindexes_everything(
    tmp_path: Path, compiler: str
) -> None:
    """Thread 4987098153: `link` moves to `real2`, which has the same layout, so
    every emitted spelling keeps its owner while the compiler reads other
    contents. A symlink in the window is the trigger, not the owner map."""
    base = _link_owner_repo(tmp_path)
    _write(tmp_path, "real2/src/x.ts", "export const x = 2;\n")
    (tmp_path / "link").unlink()
    os.symlink("real2", tmp_path / "link")
    _commit(tmp_path, "retarget link")
    members = _MOD.discover_umbrella_projects(tmp_path)
    work = tmp_path.parent / f"{tmp_path.name}-same-layout"
    selected, full_pass = _run_filter(tmp_path, work, base, b"link\0real2/src/x.ts\0", b"", members)
    assert full_pass
    assert selected == members


def test_a_nested_package_boundary_reindexes_everything(tmp_path: Path, compiler: str) -> None:
    """Thread 4987206747: a new `pkg/sub/package.json` hides the parent's
    `imports` map from `pkg/sub/a.ts`, and no field of the new file is a
    resolution field of the old one."""
    base = _manifest_outside_fixture(tmp_path)
    _write(tmp_path, "pkg/sub/package.json", json.dumps({"name": "inner"}))
    _commit(tmp_path, "nested boundary")
    members = _MOD.discover_umbrella_projects(tmp_path)
    work = tmp_path.parent / f"{tmp_path.name}-boundary"
    selected, full_pass = _run_filter(tmp_path, work, base, b"pkg/sub/package.json\0", b"", members)
    assert full_pass
    assert selected == members


def test_a_manifest_behind_a_link_spelling_reindexes_everything(
    tmp_path: Path, compiler: str
) -> None:
    """Thread 4987206748: `a` compiles `link/src/x.ts`, and the window changes
    only `real/package.json`, which maps `#shared` for it. The tracked path
    differs from the compiled spelling; a resolution field moved, so the whole
    set reindexes whatever the spelling."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {"module": "NodeNext", "moduleResolution": "NodeNext"},
                    "include": ["../link/src"],
                }
            ),
            "real/package.json": json.dumps(
                {"name": "real", "type": "module", "imports": {"#shared": "./src/one.js"}}
            ),
            "real/src/x.ts": 'import { value } from "#shared";\nexport const x = value;\n',
            "real/src/one.ts": "export const value = 1;\n",
            "real/src/two.ts": "export const value = 2;\n",
        },
    )
    os.symlink("real", tmp_path / "link")
    base = _commit(tmp_path, "link")
    _write(
        tmp_path,
        "real/package.json",
        json.dumps({"name": "real", "type": "module", "imports": {"#shared": "./src/two.js"}}),
    )
    _commit(tmp_path, "retarget the import map")
    members = _MOD.discover_umbrella_projects(tmp_path)
    work = tmp_path.parent / f"{tmp_path.name}-manifest-link"
    selected, full_pass = _run_filter(tmp_path, work, base, b"real/package.json\0", b"", members)
    assert full_pass
    assert selected == members


def test_a_manifest_change_without_resolution_fields_does_not_reindex_everything(
    tmp_path: Path, compiler: str
) -> None:
    base = _manifest_outside_fixture(tmp_path)
    _write(
        tmp_path,
        "pkg/package.json",
        json.dumps(
            {
                "name": "pkg",
                "type": "module",
                "version": "2.0.0",
                "imports": {"#shared": "./sub/one.js"},
            }
        ),
    )
    _commit(tmp_path, "bump the version")
    members = _MOD.discover_umbrella_projects(tmp_path)
    work = tmp_path.parent / f"{tmp_path.name}-version"
    _selected, full_pass = _run_filter(tmp_path, work, base, b"pkg/package.json\0", b"", members)
    assert not full_pass


def test_an_ordinary_source_edit_selects_only_its_owners(tmp_path: Path, compiler: str) -> None:
    """The case that must stay cheap: one source file, no config, no link."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/a.ts": "export const a = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["src"]}),
            "b/src/b.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/src/a.ts", "export const a = 2;\n")
    _commit(tmp_path, "edit a")
    members, selected, tree, base_tree = _selection(tmp_path, base, ["a/src/a.ts"])
    assert selected == ["a"]
    assert not _MOD.reindex_everything(members, ["a/src/a.ts"], tree, base_tree, tmp_path)


def test_a_failed_pass_keeps_a_live_alias_and_an_unowned_file_and_replaces_a_kept_one(
    tmp_path: Path, compiler: str
) -> None:
    """Thread 4987206750: `a` has no config, `a/link` points at `../real`, and
    its run failed. The compiled spelling `a/link/x.ts` and the file nobody
    compiles both still exist and keep their rows; `b/y.ts`, which `b`'s part
    replaced, does not."""
    _repo(
        tmp_path,
        {
            "a/own.ts": "export const own = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["y.ts"]}),
            "b/y.ts": "export const y = 1;\n",
            "real/x.ts": "export const x = 1;\n",
            "orphan.ts": "export const o = 1;\n",
        },
    )
    os.symlink("../real", tmp_path / "a" / "link")
    _commit(tmp_path, "alias")
    candidates = ["a/own.ts", "b/y.ts", "orphan.ts", "real/x.ts"]
    failed = _MERGE.failed_paths(candidates, {b"b/y.ts"}, tmp_path)
    assert "a/link/x.ts" in failed
    assert "orphan.ts" in failed
    assert "b/y.ts" not in failed
    (tmp_path / "orphan.ts").unlink()
    assert "orphan.ts" not in _MERGE.failed_paths(candidates, set(), tmp_path)


def test_the_failed_list_costs_one_check_per_path(
    tmp_path: Path, compiler: str, monkeypatch: Any
) -> None:
    """Thread 4987206752: the call count grows with the paths, not with their
    square."""
    seen: list[str] = []
    real = os.path.lexists

    def counting(path: Any) -> bool:
        seen.append(str(path))
        return real(path)

    monkeypatch.setattr(_MERGE.os.path, "lexists", counting)
    counts = []
    for size in (100, 200, 400):
        seen.clear()
        _MERGE.failed_paths([f"src/f{i}.ts" for i in range(size)], set(), tmp_path)
        counts.append(len(seen))
    assert counts == [100, 200, 400]


def _links_fixture(root: Path) -> str:
    """Sources and a manifest a compiler reads under a tracked link's name: a linked
    manifest, a linked file, and a linked directory below `gen`, a member with no config,
    so that no parsed tree lists its files. `NOTES.md` is linked too and compiles nowhere."""
    _repo(
        root,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"files": ["alias.ts"]}),
            "gen/own.ts": "export const own = 1;\n",
            "pkg/manifest.json": json.dumps({"imports": {"#shared": "./one.js"}}),
            "real.ts": "export const r = 1;\n",
            "real/x.ts": "export const x = 1;\n",
            "gen/y.ts": "export const y = 1;\n",
            "NOTES.md": "notes\n",
        },
    )
    os.symlink("manifest.json", root / "pkg/package.json")
    os.symlink("../real.ts", root / "a/alias.ts")
    os.symlink("../real", root / "gen/link")
    os.symlink("NOTES.md", root / "README.md")
    return _commit(root, "links")


@pytest.mark.parametrize("with_compiler", [True, False], ids=["compiler", "no compiler"])
@pytest.mark.parametrize(
    ("changed", "full"),
    [
        ("pkg/manifest.json", True),
        ("real.ts", True),
        ("real/x.ts", True),
        ("gen/y.ts", False),
        ("NOTES.md", False),
    ],
)
def test_a_changed_file_behind_a_tracked_link_reindexes_everything(
    tmp_path: Path, request: pytest.FixtureRequest, with_compiler: bool, changed: str, full: bool
) -> None:
    """The window names the file, never the link to it, so the link is what says that a
    member reads the file under another name."""
    if with_compiler:
        request.getfixturevalue("compiler")
    base = _links_fixture(tmp_path)
    _write(tmp_path, changed, "{}\n" if changed.endswith(".json") else "// changed\n")
    _commit(tmp_path, "edit")
    if with_compiler:
        tree, base_tree = _MOD.load_tree(tmp_path), _MOD.build_base_tree(tmp_path, base)
    else:
        tree, base_tree = (_MOD._Tree(configs={}, fallback="no compiler") for _ in range(2))
        base_tree.rev = base
    assert tree.fallback is None or not with_compiler
    assert _MOD.reindex_everything(["a", "gen"], [changed], tree, base_tree, tmp_path) is full


@pytest.mark.parametrize("with_compiler", [True, False], ids=["compiler", "no compiler"])
def test_the_order_of_import_conditions_steers_resolution(
    tmp_path: Path, request: pytest.FixtureRequest, with_compiler: bool
) -> None:
    """The compiler takes the first condition that matches, so reversing two keys moves an
    import to another source while the mapping still compares equal."""
    if with_compiler:
        request.getfixturevalue("compiler")
    _manifest_outside_fixture(tmp_path)
    conditions = [("types", "./sub/one.js"), ("default", "./sub/two.js")]

    def manifest(order: list[tuple[str, str]]) -> str:
        return json.dumps({"name": "pkg", "type": "module", "imports": {"#shared": dict(order)}})

    _write(tmp_path, "pkg/package.json", manifest(conditions))
    base = _commit(tmp_path, "conditions")
    _write(tmp_path, "pkg/package.json", manifest(conditions[::-1]))
    _commit(tmp_path, "reverse them")
    if with_compiler:
        tree, base_tree = _MOD.load_tree(tmp_path), _MOD.build_base_tree(tmp_path, base)
    else:
        tree, base_tree = (_MOD._Tree(configs={}, fallback="no compiler") for _ in range(2))
        base_tree.rev = base
    assert _MOD.reindex_everything(["a"], ["pkg/package.json"], tree, base_tree, tmp_path)


def test_a_failed_members_alias_is_its_own_when_another_member_owns_the_file(
    tmp_path: Path, compiler: str
) -> None:
    """`gen` has no config and reads `real/x.ts` as `gen/link/x.ts`; `real` compiles the
    file itself. They are two documents, and `gen`'s failed run lost only its own."""
    _repo(
        tmp_path,
        {
            "gen/own.ts": "export const own = 1;\n",
            "real/tsconfig.json": json.dumps({"include": ["x.ts"]}),
            "real/x.ts": "export const x = 1;\n",
        },
    )
    os.symlink("../real", tmp_path / "gen/link")
    _commit(tmp_path, "link")
    paths = ["gen/link/x.ts", "gen/own.ts", "real/x.ts"]
    tree = _MOD.load_tree(tmp_path, extra_configs=["real/tsconfig.json"])
    assert _MOD.files_of_members(tree, tmp_path, ["gen", "real"], ["gen"], paths) == {
        "gen/link/x.ts",
        "gen/own.ts",
    }


def test_the_failed_list_keeps_its_bounds_without_the_compiler(tmp_path: Path) -> None:
    """With no tree the directory still says whose file it is: a member the delta did not
    select is not listed as failed."""
    tree = _MOD._Tree(configs={}, fallback="no compiler")
    paths = ["packages/lib/b.ts", "packages/other/o.ts"]
    members = ["packages/lib", "packages/other"]
    assert _MOD.files_of_members(tree, tmp_path, members, ["packages/lib"], paths) == {
        "packages/lib/b.ts"
    }


def test_a_changed_config_reindexes_everything_without_the_compiler(tmp_path: Path) -> None:
    """Nothing says which members a config reaches when no tree was read, so its name is
    enough; an ordinary source still selects by directory."""
    _repo(tmp_path, {"a/tsconfig.json": "{}", "a/a.ts": "export const a = 1;\n"})
    tree, base_tree = (_MOD._Tree(configs={}, fallback="no compiler") for _ in range(2))
    base_tree.rev = _git(tmp_path, "rev-parse", "HEAD")
    for changed, full in (("a/tsconfig.json", True), ("a/build.json", True), ("a/a.ts", False)):
        members = ["a", "a/build.json"]
        assert _MOD.reindex_everything(members, [changed], tree, base_tree, tmp_path) is full, (
            changed
        )


@pytest.mark.parametrize("with_compiler", [True, False], ids=["compiler", "no compiler"])
@pytest.mark.parametrize("changed", ["shared/build.json", "config/opts.json"])
def test_a_changed_config_behind_a_link_reindexes_everything(
    tmp_path: Path, request: pytest.FixtureRequest, with_compiler: bool, changed: str
) -> None:
    """A member config may be a link, and a config may extend one through a linked
    directory. Neither target has to be named `tsconfig`, so any JSON behind a link counts."""
    if with_compiler:
        request.getfixturevalue("compiler")
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "app/build.json"}]}
            ),
            "a/tsconfig.json": json.dumps(
                {"extends": "./cfg/opts.json", "include": ["*.ts", "*.js"]}
            ),
            "a/one.ts": "export const one = 1;\n",
            "a/two.js": "export const two = 2;\n",
            "app/x.ts": "export const x = 1;\n",
            "config/opts.json": json.dumps({"compilerOptions": {"allowJs": False}}),
            "shared/build.json": json.dumps({"include": ["*.ts"]}),
        },
    )
    os.symlink("../config", tmp_path / "a/cfg")
    os.symlink("../shared/build.json", tmp_path / "app/build.json")
    base = _commit(tmp_path, "links")
    _write(tmp_path, changed, json.dumps({"compilerOptions": {"allowJs": True}}))
    _commit(tmp_path, "edit")
    if with_compiler:
        tree, base_tree = _MOD.load_tree(tmp_path), _MOD.build_base_tree(tmp_path, base)
    else:
        tree, base_tree = (_MOD._Tree(configs={}, fallback="no compiler") for _ in range(2))
        base_tree.rev = base
    members = ["a", "app/build.json"]
    assert _MOD.reindex_everything(members, [changed], tree, base_tree, tmp_path)


def test_a_config_that_inherits_its_sources_stays_a_member(tmp_path: Path, compiler: str) -> None:
    """`files: []` beside references reads as an umbrella, but the base it extends includes
    `src`: the compiler lists those files, so `a` emits them and an edit selects it."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps(
                {"files": [], "extends": "./base.json", "references": [{"path": "../b"}]}
            ),
            "a/base.json": json.dumps({"include": ["src"]}),
            "a/src/x.ts": "export const x = 1;\n",
            "b/tsconfig.json": json.dumps({"include": ["*.ts"]}),
            "b/b.ts": "export const b = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/src/x.ts", "export const x = 2;\n")
    _commit(tmp_path, "edit x")
    members, selected, _tree, _base_tree = _selection(tmp_path, base, ["a/src/x.ts"])
    assert "a" in members
    assert selected == ["a"]


def _chain_of_configs() -> dict[str, str]:
    files = {
        f"p{i}/build.json": json.dumps(
            {"files": [], "references": [{"path": f"../p{i + 1}/build.json"}]}
        )
        for i in range(1, 7)
    }
    return {
        **files,
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "p1/build.json"}]}),
        "p7/build.json": json.dumps({"include": ["src"]}),
        "p7/src/y.ts": "export const y = 1;\n",
    }


@pytest.mark.parametrize(
    ("files", "changed", "member"),
    [
        (
            {
                "tsconfig.json": json.dumps({"files": [], "references": [{"path": ".storybook"}]}),
                ".storybook/tsconfig.json": json.dumps({"include": ["src"]}),
                ".storybook/src/x.ts": "export const x = 1;\n",
            },
            ".storybook/src/x.ts",
            ".storybook",
        ),
        (_chain_of_configs(), "p7/src/x.ts", "p7/build.json"),
        (
            {
                "tsconfig.json": json.dumps(
                    {"files": [], "references": [{"path": "app/tsconfig.scip.json"}]}
                ),
                "app/tsconfig.scip.json": json.dumps({"include": ["src"]}),
                "app/src/x.ts": "export const x = 1;\n",
            },
            "app/src/x.ts",
            "app/tsconfig.scip.json",
        ),
    ],
    ids=["hidden directory", "long chain", "tracked scip config"],
)
def test_a_source_no_read_config_holds_selects_the_member_of_its_directory(
    tmp_path: Path, compiler: str, files: dict[str, str], changed: str, member: str
) -> None:
    """The tree can miss a config the full pass runs. Its member is known all the same, and
    the directory says which one a file nobody claims belongs to."""
    _repo(tmp_path, files)
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, changed, "export const x = 2;\n")
    _commit(tmp_path, "edit")
    members, selected, _tree, _base_tree = _selection(tmp_path, base, [changed])
    assert members == [member]
    assert selected == [member]


def test_a_source_outside_every_member_reindexes_everything_without_the_compiler(
    tmp_path: Path,
) -> None:
    """A config may list `../outside.ts`. With no owner map nothing says whose file it is."""
    _repo(tmp_path, {"a/a.ts": "export const a = 1;\n", "outside.ts": "export const o = 1;\n"})
    tree, base_tree = (_MOD._Tree(configs={}, fallback="no compiler") for _ in range(2))
    base_tree.rev = _git(tmp_path, "rev-parse", "HEAD")
    assert _MOD.reindex_everything(["a"], ["a/a.ts", "outside.ts"], tree, base_tree, tmp_path)
    assert not _MOD.reindex_everything(["a"], ["a/a.ts"], tree, base_tree, tmp_path)


def test_a_source_a_read_config_leaves_out_selects_nothing(tmp_path: Path, compiler: str) -> None:
    """The directory decides only for a member the tree did not read. `a` was read and leaves
    `a/tools` out, so an edit there costs no indexer run."""
    _repo(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "a"}]}),
            "a/tsconfig.json": json.dumps({"include": ["src"]}),
            "a/src/x.ts": "export const x = 1;\n",
            "a/tools/t.ts": "export const t = 1;\n",
        },
    )
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "a/tools/t.ts", "export const t = 2;\n")
    _commit(tmp_path, "edit a tool")
    members, selected, _tree, _base_tree = _selection(tmp_path, base, ["a/tools/t.ts"])
    assert members == ["a"]
    assert selected == []
