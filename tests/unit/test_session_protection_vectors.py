"""The shared session protection vectors: the Python client's walk gives each vector its
outcome, and the file has the form every client's reader expects."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from loom.session_protection import SessionProtection, SessionProtectionUnavailable

from server.core.paths import REPO_ROOT

_FILE = REPO_ROOT / "sdk/testdata/session_protection_vectors.json"
_DOCUMENT: dict[str, Any] = json.loads(_FILE.read_text())
_VECTORS: list[dict[str, Any]] = _DOCUMENT["vectors"]
_OUTCOMES = {"mirrored", "clean", "refused"}


def _envelope(vector: dict[str, Any]) -> dict[str, Any]:
    """The vector's envelope with each fill applied in order. A filled array holds
    separate copies: the walk refuses a node it meets twice."""
    envelope: dict[str, Any] = copy.deepcopy(vector["envelope"])
    for fill in vector.get("fill", []):
        value = dict(fill["value"])
        repeat = fill.get("text_repeat")
        if repeat is not None:
            value["text"] = repeat["unit"] * repeat["count"]
        envelope[fill["key"]] = [copy.deepcopy(value) for _ in range(fill["count"])]
    return envelope


@pytest.mark.parametrize("vector", _VECTORS, ids=[vector["name"] for vector in _VECTORS])
def test_the_python_walk_gives_each_vector_its_outcome(
    vector: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the Python walk and the shared file disagree on one vector: every
    client's walk is tested against the same file, so one of the two is wrong."""
    family = SessionProtection.create(base=tmp_path / "state")
    envelope = _envelope(vector)
    if vector["expect"] == "refused":
        with pytest.raises(SessionProtectionUnavailable):
            family.observe(envelope)
        assert family.protected
        return
    assert family.observe(envelope) is envelope
    assert family.protected is (vector["expect"] == "mirrored")


def test_every_vector_is_well_formed() -> None:
    """Fails on a key a reader does not know, a repeated name, an outcome outside the
    three, or a fill of a key its envelope lacks: each client's reader refuses those."""
    assert set(_DOCUMENT) == {"description", "vectors"}
    assert isinstance(_DOCUMENT["description"], str) and _DOCUMENT["description"]
    names = [vector["name"] for vector in _VECTORS]
    assert len(names) == len(set(names)) and names
    assert _FILE.read_text().isascii()
    for vector in _VECTORS:
        name = vector["name"]
        assert set(vector) <= {"name", "envelope", "expect", "fill"}, name
        assert {"name", "envelope", "expect"} <= set(vector), name
        assert isinstance(vector["envelope"], dict), name
        assert vector["expect"] in _OUTCOMES, name
        for fill in vector.get("fill", []):
            assert set(fill) <= {"key", "count", "value", "text_repeat"}, name
            assert {"key", "count", "value"} <= set(fill), name
            assert fill["key"] in vector["envelope"], name
            assert type(fill["count"]) is int and fill["count"] > 0, name
            assert isinstance(fill["value"], dict), name
            if "text_repeat" in fill:
                assert set(fill["text_repeat"]) == {"unit", "count"}, name
                assert isinstance(fill["text_repeat"]["unit"], str), name
                assert type(fill["text_repeat"]["count"]) is int, name
