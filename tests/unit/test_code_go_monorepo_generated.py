"""A Go monorepo's imports resolve through its module index, and generated
content is refused when the entry says so (the repo's own `.gitattributes`
linguist patterns join the ignore layer)."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.denylist import (
    Denylist,
    denylist_for,
    is_generated,
    load_denylist,
    parse_gitattributes,
)
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.lang_go import (
    go_imports,
    go_module_index,
    go_modules,
    go_resolve_imports_indexed,
    go_wanted_paths,
    parse_go,
)
from server.code.domain.index.repos import configured_repos
from server.settings import settings
from tests.unit.code_fixtures import grows_linearly, repo_config

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")

MODS = {
    "go.mod": "module example.com/mono\n\ngo 1.22\n\nreplace (\n"
    "\tgo.yaml.in/yaml/v2 v2.4.3 => ./internal/patches/yaml\n)\n",
    "svc/go.mod": "module example.com/mono/svc\n\nrequire example.com/mono/lib v0.0.0\n\n"
    "replace example.com/mono/lib => ../lib\n",
    "lib/go.mod": "module example.com/mono/lib\n",
    "tools/airgap/go.mod": "module example.com/mono/airgap-tools\n"
    "replace example.com/outside => ../../../elsewhere\n",
}


def test_module_index_orders_longest_first_and_reads_relative_replaces() -> None:
    index = go_module_index(MODS)
    assert index[0][0] == "example.com/mono/airgap-tools"  # a module path unlike its directory
    assert ("example.com/mono/svc", "svc") in index and ("example.com/mono/lib", "lib") in index
    assert ("example.com/mono", "") in index
    # a relative replace maps the replaced path onto its directory; a replace
    # that climbs above the root names nothing
    assert ("go.yaml.in/yaml/v2", "internal/patches/yaml") in index
    assert not any(m == "example.com/outside" for m, _ in index)
    # a go.mod's own module line beats a replace onto the same path
    idx2 = go_module_index(
        {"a/go.mod": "module x/a\nreplace x/b => ../elsewhere\n", "b/go.mod": "module x/b\n"}
    )
    assert dict(idx2)["x/b"] == "b"


def test_module_for_picks_the_nearest_module_at_a_slash_boundary() -> None:
    index = go_module_index(MODS)
    assert go_modules(index)("example.com/mono/svc/internal/h") == (
        "example.com/mono/svc",
        "svc",
    )
    assert go_modules(index)("example.com/mono/lib/store") == ("example.com/mono/lib", "lib")
    assert go_modules(index)("example.com/mono/cmd") == ("example.com/mono", "")
    assert go_modules(index)("example.com/mono/svcx") == ("example.com/mono", "")  # not `svc/`
    assert go_modules(index)("example.com/mono/airgap-tools/x") == (
        "example.com/mono/airgap-tools",
        "tools/airgap",
    )
    assert go_modules(index)("fmt") == ("", "")
    assert go_modules(index)("github.com/jackc/pgx/v5") == ("", "")


def test_indexed_resolution_returns_hits_and_the_listing_rungs_input() -> None:
    index = go_module_index(MODS)
    specs = [
        "fmt",
        "example.com/mono/lib/store",
        "example.com/mono/svc/internal/handler",
        "example.com/mono/airgap-tools/cli",
    ]
    wanted = go_wanted_paths(specs, index)
    assert "lib/store/store.go" in wanted and "tools/airgap/cli/cli.go" in wanted
    assert not any(w.startswith("fmt") for w in wanted)
    present = {"lib/store/store.go", "svc/internal/handler/serve.go"}
    resolved, unresolved = go_resolve_imports_indexed(specs, index, present)
    assert resolved == ["lib/store/store.go"]
    # the two in-repository imports no conventional name satisfied, with the
    # package directory the listing rung reads; `fmt` is outside every module
    assert unresolved == [
        ("example.com/mono/svc/internal/handler", "svc/internal/handler"),
        ("example.com/mono/airgap-tools/cli", "tools/airgap/cli"),
    ]


def test_parse_keeps_raw_imports_for_the_resolver() -> None:
    pf = parse_go(
        "svc/main.go", b'package main\nimport (\n\t"fmt"\n\t"example.com/mono/lib/store"\n)\n'
    )
    assert go_imports(pf) == ["fmt", "example.com/mono/lib/store"]
    assert pf.includes == []


# ---------------------------------------------------------------- generated content


def test_long_generated_go_strings_keep_imports_queries_and_calls() -> None:
    from server.code.domain.extract import edges_treesitter as edges
    from server.code.domain.extract.go_receivers import GoReceiverTyper
    from server.code.domain.extract.lang_go import go_import_aliases, go_sql_units

    # A generator wraps a string with one addition for every line.
    source = (
        b'package data\nimport (log "fmt"; _ "example.invalid/pgx")\n'
        + b"const schema = "
        + b" +\n".join([b'"field"'] * 4096)
        + b"\nfunc PrintSchema() { log.Print(schema) }\n"
        + b"func Handle() { PrintSchema()\n"
        + b'query := "SELECT id FROM entries" +\n'
        + b'" " +\n' * 4096
        + b'" WHERE id = 42"\nlog.Print(query) }\n'
    )
    pf = parse_go("store/data.go", source)
    assert go_imports(pf) == ["fmt", "example.invalid/pgx"]
    assert go_import_aliases(pf) == {"log": "fmt"}
    assert [" ".join(i.text.split()) for i in go_sql_units(pf).islands] == [
        "SELECT id FROM entries WHERE id = 42"
    ]
    assert "PrintSchema" in edges.collect_call_names(pf)
    assert any(name == "PrintSchema" for _, name in edges.call_sites(pf))
    assert not GoReceiverTyper(pf).chain_fields()
    assert any(
        e.from_qualified_name.endswith("::Handle") and e.to_qualified_name.endswith("::PrintSchema")
        for e in edges.extract_edges(pf, {})
    )


def test_go_generated_header_before_the_package_clause() -> None:
    assert (
        is_generated(
            "a/x.pb.go",
            b"// Code generated by protoc-gen-go. DO NOT EDIT.\n// versions:\npackage pb\n",
        )
        == "header:go"
    )
    licensed = b"/*\nCopyright 2024.\n*/\n\n// Code generated by controller-gen. DO NOT EDIT.\n\npackage v1\n"
    assert is_generated("api/v1/zz_generated.deepcopy.go", licensed) == "header:go"
    # the convention: the comment counts only BEFORE the package clause
    assert is_generated("a/x.go", b"package main\n// Code generated by hand. DO NOT EDIT.\n") == ""
    assert (
        is_generated(
            "a/x.go", b"// Code generated? no: this file is generated by hand\npackage x\n"
        )
        == ""
    )
    assert is_generated("a/x.go", b"package x\n\nfunc F() {}\n") == ""


def test_generated_marker_in_the_first_lines_of_any_language() -> None:
    assert is_generated(
        "a/x.ts", b"/* eslint-disable */\n// @generated by graphql-codegen\nexport {};\n"
    ) == ("marker:@generated")
    assert is_generated("a/x.py", b"# @generated\nX = 1\n") == "marker:@generated"
    assert is_generated("a/x.ts", b"const a = 1;\n" * 10 + b"// @generated\n") == ""  # too far down
    assert is_generated("a/x.md", b"The word @generated in prose is not a marker\n") == ""


def test_gitattributes_linguist_patterns_become_ignore_globs() -> None:
    text = (
        "# fixtures\n"
        "op/util/spawn/testdata/**/*.json linguist-generated=true\n"
        "op/util/spawn/testdata/**/*.hash linguist-generated=true\n"
        "stress/.claude/rules/*.md linguist-generated\n"
        "third/** linguist-vendored\n"
        "docs/*.md linguist-documentation\n"
        "src/*.go -linguist-generated\n"
        "*.go text eol=lf\n"
    )
    pats = parse_gitattributes(text)
    assert pats == (
        "op/util/spawn/testdata/**/*.json",
        "op/util/spawn/testdata/**/*.hash",
        "stress/.claude/rules/*.md",
        "third/**",
    )
    d = Denylist(patterns=pats)
    assert d.reason("op/util/spawn/testdata/Flags/00451868.server.hash").startswith(
        "excluded: pattern"
    )
    assert d.reason("op/util/spawn/spawn.go") == ""
    assert d.reason("third/lib/x.c").startswith("excluded: pattern")


def test_refusal_orders_path_then_binary_then_generated_per_entry() -> None:
    gen = b"// Code generated by mockery v2. DO NOT EDIT.\npackage mocks\n"
    off = Denylist()
    assert off.refusal("m/mock_store.go", gen) == ""  # the entry did not ask
    assert off.refusal("m/blob.go", b"\x00\x01") == "excluded: binary"
    on = Denylist(exclude_generated=True, patterns=("vendor/",))
    assert on.refusal("m/mock_store.go", gen) == "excluded: generated (header:go)"
    assert on.refusal("vendor/m/mock_store.go", gen) == "excluded: pattern vendor/"
    assert on.refusal("m/store.go", b"package store\n") == ""


def test_repo_entry_carries_exclude_generated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        ('[{"namespace": "code-mono", "exclude_generated": true}, {"namespace": "code-other"}]'),
    )
    monkeypatch.setattr(settings, "code_ingest_exclude", "", raising=False)
    a, b = configured_repos()
    assert a.exclude_generated is True and b.exclude_generated is False
    gen = b"// Code generated by protoc-gen-go. DO NOT EDIT.\npackage pb\n"
    assert denylist_for(a).refusal("api/x.pb.go", gen).startswith("excluded: generated")
    assert denylist_for(b).refusal("api/x.pb.go", gen) == ""
    assert (
        denylist_for(b, attributes_text="gen/** linguist-generated\n")
        .reason("gen/a.go")
        .startswith("excluded: pattern")
    )


@pytest.mark.asyncio
async def test_load_denylist_reads_the_gitattributes_beside_the_ignore_file() -> None:
    def Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            git_dir="/nowhere",
            ignore_file=".loomignore",
            exclude=(),
            include_contrib=False,
            exclude_generated=True,
        )

    files = {".loomignore": b"*.snap\n", ".gitattributes": b"fixtures/** linguist-generated=true\n"}

    async def show_file(_git_dir: str, _sha: str, name: str, max_bytes: int = 0) -> bytes | None:
        return files.get(name)

    d = await load_denylist(Cfg(), "abc", show_file)
    assert d.reason("a/b.snap").startswith("excluded: pattern *.snap")
    assert d.reason("fixtures/x/y.json").startswith("excluded: pattern fixtures/**")
    assert d.exclude_generated is True


def test_infrastructure_extensions_chunk_as_config_and_rules_as_docs() -> None:
    assert detect_by_extension("x/policy.rego") == "config"
    assert detect_by_extension("grafana/dash.libsonnet") == "jsonnet"
    # Terraform and terragrunt have a lane of their own
    for p in ("infra/main.tf", "env/prod.tfvars", "live/terragrunt.hcl"):
        assert detect_by_extension(p) == "hcl", p
    assert detect_by_extension(".cursor/rules/go.mdc") == "doc"
    assert detect_by_extension("experiments/x/dashboard.html") == "doc"
    assert detect_by_extension("go.sum") == ""  # a checksum list is not indexed


def test_a_go_mod_line_of_one_long_replace_token_costs_linear_time() -> None:
    from server.code.domain.extract.lang_go import _GO_MOD_REPLACE_RE

    grows_linearly(lambda n: list(_GO_MOD_REPLACE_RE.finditer("a=>" * n + "a b")), 2_000, 8_000)
