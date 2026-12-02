"""Merge isolated scip-typescript Index files into one index."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_merge_indexes.py"
_SPEC = importlib.util.spec_from_file_location("scip_merge_indexes", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _index_with_docs(relative_paths: list[str], texts: list[str] | None = None) -> bytes:
    scip_pb2 = _MOD._ensure_scip_pb2()
    idx = scip_pb2.Index()
    idx.metadata.project_root = "file:///repo"
    for i, path in enumerate(relative_paths):
        doc = idx.documents.add()
        doc.relative_path = path
        if texts is not None:
            doc.text = texts[i]
    return idx.SerializeToString()


def test_merge_concatenates_documents_and_skips_empty_parts(tmp_path: Path) -> None:
    a = tmp_path / "a.scip"
    b = tmp_path / "b.scip"
    empty = tmp_path / "empty.scip"
    a.write_bytes(_index_with_docs(["packages/app/src/a.ts"]))
    b.write_bytes(_index_with_docs(["packages/lib/src/b.ts"]))
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([a, empty, b], out)
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert merged.metadata.project_root == "file:///repo"
    assert [d.relative_path for d in merged.documents] == [
        "packages/app/src/a.ts",
        "packages/lib/src/b.ts",
    ]


def test_merge_of_only_empty_files_is_zero_bytes(tmp_path: Path) -> None:
    empty = tmp_path / "empty.scip"
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([empty], out)
    assert out.read_bytes() == b""


def test_merge_drops_referenced_documents_in_favor_of_the_owner(tmp_path: Path) -> None:
    dependent = tmp_path / "app.scip"
    owner = tmp_path / "lib.scip"
    # An isolated run on app still follows the reference into lib.
    dependent.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/lib/src/b.ts"],
            ["from-app", "from-app-ref"],
        )
    )
    owner.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["from-lib"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [dependent, owner],
        out,
        projects=["packages/app", "packages/lib"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/lib/src/b.ts": "from-lib",
    }


def test_merge_without_projects_keeps_the_last_copy_of_a_path(tmp_path: Path) -> None:
    first = tmp_path / "first.scip"
    second = tmp_path / "second.scip"
    first.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["first"]))
    second.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["second"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([first, second], out)
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/lib/src/b.ts"]
    assert merged.documents[0].text == "second"


def test_merge_prefers_the_longest_project_scope(tmp_path: Path) -> None:
    app = tmp_path / "app.scip"
    widget = tmp_path / "widget.scip"
    app.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/app/widget/src/w.ts"],
            ["app", "from-app"],
        )
    )
    widget.write_bytes(_index_with_docs(["packages/app/widget/src/w.ts"], ["from-widget"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, widget],
        out,
        projects=["packages/app", "packages/app/widget"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "app",
        "packages/app/widget/src/w.ts": "from-widget",
    }


def test_merge_keeps_documents_from_sibling_tsconfigs(tmp_path: Path) -> None:
    """Explicit tsconfigs in one directory share project_scope; unique docs must stay."""
    app = tmp_path / "app.scip"
    test = tmp_path / "test.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    test.write_bytes(_index_with_docs(["packages/app/src/a.spec.ts"], ["from-test"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, test],
        out,
        projects=["packages/app/tsconfig.app.json", "packages/app/tsconfig.test.json"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/app/src/a.spec.ts": "from-test",
    }


def test_merge_sibling_tsconfigs_keep_the_last_copy_of_an_overlapping_path(
    tmp_path: Path,
) -> None:
    first = tmp_path / "app.scip"
    second = tmp_path / "test.scip"
    first.write_bytes(_index_with_docs(["packages/app/src/shared.ts"], ["from-app"]))
    second.write_bytes(_index_with_docs(["packages/app/src/shared.ts"], ["from-test"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [first, second],
        out,
        projects=["packages/app/tsconfig.app.json", "packages/app/tsconfig.test.json"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/app/src/shared.ts"]
    assert merged.documents[0].text == "from-test"


def test_merge_drops_unowned_references_when_the_owner_is_absent(tmp_path: Path) -> None:
    """A subset rebuild must not keep documents from a package that was not indexed."""
    dependent = tmp_path / "app.scip"
    dependent.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/lib/src/b.ts"],
            ["from-app", "from-app-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([dependent], out, projects=["packages/app"])
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"packages/app/src/a.ts": "from-app"}


def test_merge_keeps_documents_from_a_root_level_tsconfig(tmp_path: Path) -> None:
    """A root tsconfig.app.json must not have its documents dropped as unowned."""
    app = tmp_path / "app.scip"
    app.write_bytes(_index_with_docs(["src/main.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([app], out, projects=["tsconfig.app.json"])
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-app"}


def test_merge_prefers_a_nested_member_over_a_root_tsconfig(tmp_path: Path) -> None:
    root = tmp_path / "root.scip"
    app = tmp_path / "app.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root, app],
        out,
        projects=["tsconfig.app.json", "packages/app"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root", "packages/app/src/a.ts": "from-app"}


def test_merge_drops_followed_docs_from_a_root_tsconfig_when_the_member_is_absent(
    tmp_path: Path,
) -> None:
    """A subset rebuild of tsconfig.app.json must not keep packages/app rows."""
    root = tmp_path / "root.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root],
        out,
        projects=["tsconfig.app.json"],
        known_projects=["tsconfig.app.json", "packages/app"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root"}


def test_merge_keeps_docs_when_project_is_a_generated_tsconfig_scip_json(
    tmp_path: Path,
) -> None:
    """A member named dir/tsconfig.scip.json must match known-project dir."""
    app = tmp_path / "app.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app],
        out,
        projects=["packages/app/tsconfig.scip.json"],
        known_projects=["packages/app"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"packages/app/src/a.ts": "from-app"}


def test_merge_drops_root_docs_when_sibling_app_configs_share_the_owner_scope(
    tmp_path: Path,
) -> None:
    """A root index merged last must not replace docs from a more specific dir."""
    app = tmp_path / "app.scip"
    test = tmp_path / "test.scip"
    root = tmp_path / "root.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    test.write_bytes(_index_with_docs(["packages/app/src/a.spec.ts"], ["from-test"]))
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, test, root],
        out,
        projects=[
            "packages/app/tsconfig.app.json",
            "packages/app/tsconfig.test.json",
            "tsconfig.app.json",
        ],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/app/src/a.spec.ts": "from-test",
        "src/main.ts": "from-root",
    }


def test_merge_prefers_a_one_character_member_over_a_root_tsconfig(tmp_path: Path) -> None:
    """A root scope '.' must not tie a one-character member directory."""
    root = tmp_path / "root.scip"
    member = tmp_path / "a.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "a/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    member.write_bytes(_index_with_docs(["a/src/a.ts"], ["from-a"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root, member],
        out,
        projects=["tsconfig.app.json", "a"],
        known_projects=["tsconfig.app.json", "a"],
    )
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root", "a/src/a.ts": "from-a"}


def test_a_failed_member_owns_the_paths_the_merge_would_take_from_it() -> None:
    """A nested member that indexed keeps its own paths; a generated target names
    its directory's scope."""
    known = ["src", "src/infra", "pkg", "tsconfig.repo.json"]
    paths = ["src/main.ts", "src/infra/net.ts", "pkg/a.ts", "eslint.config.mjs", "x/y.ts"]
    assert _MOD.owned_by(paths, ["src"], known) == ["src/main.ts"]
    assert _MOD.owned_by(paths, ["pkg/tsconfig.scip.json"], known) == ["pkg/a.ts"]
    assert _MOD.owned_by(paths, ["tsconfig.repo.json"], known) == ["eslint.config.mjs", "x/y.ts"]


def _failed_paths(tmp_path: Path, indexed: str, failed: str, docs: list[str]) -> str:
    """Root `tsconfig.app.json` and `tsconfig.node.json`, one indexed, one failed."""
    part = tmp_path / "part.scip"
    part.write_bytes(_index_with_docs(docs))
    candidates = tmp_path / "candidates.txt"
    candidates.write_text("src/main.ts\nsrc/App.tsx\nvite.config.ts\n")
    out = tmp_path / "failed.txt"
    args = ["--output", str(tmp_path / "merged.scip"), "--project", indexed]
    args += ["--known-project", "tsconfig.app.json", "--known-project", "tsconfig.node.json"]
    args += ["--failed-project", failed, "--paths", str(candidates), "--failed-paths", str(out)]
    assert _MOD.main([*args, str(part)]) == 0
    return out.read_text()


def test_a_failing_sibling_tsconfig_fails_only_the_files_no_sibling_indexed(
    tmp_path: Path,
) -> None:
    """Sibling tsconfigs share the scope '.': a file is failed only when the failed
    sibling is among its owners and no sibling that indexed holds its document."""
    app_failed = _failed_paths(
        tmp_path, "tsconfig.node.json", "tsconfig.app.json", ["vite.config.ts"]
    )
    assert app_failed == "src/main.ts\nsrc/App.tsx\n"
    node_failed = _failed_paths(
        tmp_path, "tsconfig.app.json", "tsconfig.node.json", ["src/main.ts", "src/App.tsx"]
    )
    assert node_failed == "vite.config.ts\n"
