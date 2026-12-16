"""Stored approval digests do not decide complete-value provenance."""

from __future__ import annotations

import json

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import provenance
from server.memory.app.set_commit import _SetWrite
from server.memory.app.write import _set_build_memory_row
from tests.unit.test_memory_verify import _row


def _write(old, value, *, restated):
    w = _SetWrite(
        input=MemorySetInput(
            org=old.org,
            namespace=old.namespace,
            agent=old.agent,
            memory_key=old.memory_key,
            memory_type=old.memory_type,
            value=value,
            classify=False,
        ),
        version=old.version + 1,
        retyped_from="",
        existing=old,
        expires_at=None,
        serialized_value=json.dumps(value),
        new_sha=sha256_value(value),
        restated=restated,
    )
    _set_build_memory_row(w)
    return w.memory_row


@pytest.mark.parametrize("digest", ["", "0"])
def test_restatement_replaces_an_unset_digest(digest):
    value = {"keep": 1, "omitted": None}
    old = _row(value=value, content_sha256=digest)
    written = _write(old, value, restated=True)
    assert written["content_sha256"] == sha256_value(value)


@pytest.mark.parametrize("writer", ["", "codex"])
@pytest.mark.parametrize("restated", [False, True])
def test_capture_origin_follows_complete_equality(monkeypatch, writer, restated):
    full, projection = {"keep": 1, "omitted": None}, {"keep": 1}
    token = sha256_value(projection)
    old = _row(
        value=full,
        content_sha256=token,
        verified_by="human:reader",
        verified_sha256=token,
        capture_origin="claude-code",
        capture_sha256=token,
    )
    monkeypatch.setattr(provenance, "capture_origin", lambda: writer)
    written = _write(old, full if restated else projection, restated=restated)
    origin = "claude-code" if restated else writer
    assert (written["capture_origin"], written["capture_sha256"]) == (
        origin,
        token if origin else "",
    )
