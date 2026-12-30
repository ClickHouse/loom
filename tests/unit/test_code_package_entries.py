"""Manifest order and read bounds for the package entry search prior."""

from __future__ import annotations

import json

from server.code.domain.index.package_entries import ordered_lead_groups


def _candidates(**fields: object) -> list[str]:
    return ordered_lead_groups([("package.json", json.dumps(fields))])[0][1]


def test_package_entry_precedes_a_cli_and_an_unrelated_index() -> None:
    paths = _candidates(main="lib/widget.js", bin={"demo": "bin/demo.ts"})
    present = {"src/widget.ts", "src/index.ts", "bin/demo.ts", "lib/widget.js"}
    assert next(path for path in paths if path in present) == "src/widget.ts"
    assert "bin/demo.ts" in paths
    assert "src/index.ts" not in paths


def test_import_precedes_require_regardless_of_filename() -> None:
    paths = _candidates(exports={".": {"require": "./a.cjs", "import": "./z.mjs"}})
    assert "z.mjs" in paths
    assert "a.cjs" not in paths


def test_source_conditions_and_arrays_skip_declarations() -> None:
    paths = _candidates(exports=[{"types": "./decl.d.ts"}, {"import": "./src/app.ts"}])
    assert paths[0] == "src/app.ts"


def test_only_one_page_of_candidates_per_manifest() -> None:
    paths = _candidates(bin={f"tool{i}": f"./bin/tool{i}.js" for i in range(200)})
    assert "bin/tool0.js" in paths
    assert len(paths) <= 50


def test_broken_manifests_do_not_hide_another_package() -> None:
    manifests = [
        ("package.json", "[" * 2000 + "]" * 2000),
        ("packages/demo/package.json", '{"main":"./index.js"}'),
    ]
    groups = ordered_lead_groups(manifests)
    assert [path for path, _ in groups] == ["packages/demo/package.json"]


def test_workspace_name_does_not_hide_the_repository_package() -> None:
    manifests = [
        ("package.json", '{"private":true, "name":"workspace"}'),
        ("packages/other/package.json", '{"main":"index.js"}'),
        ("packages/widget/package.json", '{"main":"index.js"}'),
    ]
    groups = ordered_lead_groups(manifests, preferred="widget")
    assert [path for path, _ in groups] == ["packages/widget/package.json"]


def test_documentation_and_ci_packages_do_not_lead_a_tour() -> None:
    manifests = [
        (f"{directory}/package.json", '{"main":"./src/index.ts"}')
        for directory in (
            "apps/widget-docs",
            "packages/widget-documentation",
            "ci",
            "packages/core",
        )
    ]
    groups = ordered_lead_groups(manifests, preferred="widget")
    assert [path for path, _ in groups] == ["packages/core/package.json"]
