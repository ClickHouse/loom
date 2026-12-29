"""The parser extras must exclude a build that crashes on ordinary Python files."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("project", "extra"), [(".", "code"), (".", "scip"), ("sdk/python", "scip")]
)
def test_parser_extras_exclude_the_crashing_binding(project: str, extra: str) -> None:
    manifest = tomllib.loads((_ROOT / project / "pyproject.toml").read_text())
    requirements = map(Requirement, manifest["project"]["optional-dependencies"][extra])
    (parser,) = [r for r in requirements if r.name == "tree-sitter"]
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    (pinned,) = [p["version"] for p in lock["package"] if p["name"] == "tree-sitter"]
    assert "0.26.0" not in parser.specifier
    assert pinned in parser.specifier
