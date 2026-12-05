"""Keep the generated Rust wire models aligned with the server's wire fields, and each file
within the size the code-scanning job extracts."""

import ast
import re
from pathlib import Path

import scripts.codegen.rust_schema_fixtures as fixtures
import scripts.codegen.sdk_rust_gen as gen

ROOT = Path(__file__).resolve().parents[2]


def test_rust_search_hit_covers_server_wire_fields() -> None:
    tree = ast.parse((ROOT / "server/memory/api/models_search.py").read_text())
    model = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "_MemorySearchHit"
    )
    expected = {
        node.target.id
        for node in model.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and not node.target.id.startswith("_")
    }
    source = "".join(p.read_text() for p in (ROOT / "sdk/rust/src/wire_models").glob("*.rs"))
    hit = source.split("pub struct MemorySearchHit {", 1)[1].split("\n}", 1)[0]
    actual = set(re.findall(r"pub (\w+):", hit))
    assert actual == expected, f"missing={expected - actual}, extra={actual - expected}"


def test_selected_contracts_and_default_fixtures_are_generated_without_a_toolchain(
    monkeypatch,
) -> None:
    monkeypatch.setattr(gen, "rustfmt", lambda text: text)
    monkeypatch.setattr(fixtures, "rustfmt", lambda text: text)
    source = gen.build(gen.CONVENIENCE_OPS)
    assert all(f'client.call("{op}"' in source for op in gen.CONVENIENCE_OPS)
    fixture = fixtures.build_fixture()
    assert "pub flag: Option<bool>" in fixture
    assert 'serde_json::from_str("false")' in fixture
    assert "DefaultsLabel::Empty" in fixture


def test_mod_rs_declares_each_wire_model_file_and_none_nears_the_scan_limit() -> None:
    """Half the 2 MiB per file the code-scanning job extracts: a group past it must be split."""
    files = sorted((ROOT / "sdk/rust/src/wire_models").glob("*.rs"))
    head = (ROOT / "sdk/rust/src/wire_models/mod.rs").read_text()
    declared = re.findall(r"^mod (\w+);$", head, flags=re.M)
    assert sorted(declared) == [p.stem for p in files if p.stem != "mod"]
    assert [p.name for p in files if p.stat().st_size > 1024 * 1024] == []
