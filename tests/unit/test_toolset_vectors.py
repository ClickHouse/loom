"""The shared toolset vectors (`sdk/testdata/toolset_vectors.json`): the server's
`canonical_toolset` and the Python SDK's copy give each vector's `canonical`, as the
TypeScript suite checks for its copy, and the SDK bounds `--toolset` as the mint does."""

from __future__ import annotations

import json
from typing import Any

import pytest
from loom._toolsets import canonical_toolset
from loom.ops import TOOLSET_MAX_CHARS

from server.core.paths import REPO_ROOT
from server.operations import toolsets

# A missing file fails collection: the server and both SDKs are held to this one file.
_VECTORS: list[dict[str, Any]] = json.loads(
    (REPO_ROOT / "sdk/testdata/toolset_vectors.json").read_text(encoding="utf-8")
)["vectors"]


def test_each_vector_is_named_once() -> None:
    names = [vector["name"] for vector in _VECTORS]
    assert names and len(names) == len(set(names))


@pytest.mark.parametrize("vector", _VECTORS, ids=lambda v: str(v["name"]))
def test_the_server_and_the_sdk_name_a_toolset_alike(vector: dict[str, Any]) -> None:
    assert toolsets.canonical_toolset(vector["toolset"]) == vector["canonical"]
    assert canonical_toolset(vector["toolset"]) == vector["canonical"]


def test_the_sdk_bounds_a_toolset_as_the_mint_does() -> None:
    assert TOOLSET_MAX_CHARS == toolsets.TOOLSET_MAX_CHARS
