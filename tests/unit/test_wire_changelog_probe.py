"""scripts/codegen/wire_changelog.py's registry probe reads the operation
registry where it lives: the release notes' wire diff depends on it. The probe
runs in process here; tests/integration/test_wire_changelog_snapshot.py runs it
against an archived revision."""

from __future__ import annotations

import contextlib
import io
import json
from typing import Any

import pydantic

from scripts.codegen import wire_changelog
from server.operations.base import Role


def test_the_probe_reads_the_registry() -> None:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(wire_changelog._PROBE, {})
    ops = json.loads(out.getvalue())["ops"]
    assert {"memory.set", "memory.search", "memory.get", "code.search"} <= set(ops)
    assert "memory_key" in ops["memory.set"]["request_fields"]
    assert ops["knowledge.get"]["mcp_tool"] == "loom_fetch"


def test_a_renamed_tool_is_a_change_the_release_notes_name() -> None:
    a = {"build_commit": "aaaa1111", "ops": {"knowledge.get": {"mcp_tool": "loom_knowledge_get"}}}
    b = {"build_commit": "bbbb2222", "ops": {"knowledge.get": {"mcp_tool": "loom_fetch"}}}
    d = wire_changelog.diff_snapshots(a, b)
    assert d["changed"] == {
        "knowledge.get": {"mcp_tool": {"from": "loom_knowledge_get", "to": "loom_fetch"}}
    }
    md = wire_changelog.render_markdown(d, a, b)
    assert "- `knowledge.get`: mcp_tool loom_knowledge_get → loom_fetch" in md


def test_the_probe_records_what_the_catalogue_serves() -> None:
    """Fails when the probe leaves out an attribute `_COMPARED_ATTRS` names (the diff skips
    an attribute missing on either side, so the release notes would never show it change)
    or records another value than the capability catalogue serves for it: `replays` false
    for a read, `mcp_tier` core for a synthetic tool's op."""
    from server.operations.capabilities import capability_snapshot

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(wire_changelog._PROBE, {})
    probed = json.loads(out.getvalue())["ops"]
    served = capability_snapshot()["ops"]
    assert set(probed) == set(served)
    for name, spec in probed.items():
        for attr in wire_changelog._COMPARED_ATTRS:
            assert spec[attr] == served[name][attr], (name, attr)
    assert probed["search.query"]["mcp_tier"] == "core"
    assert probed["memory.set"]["replays"] is True
    assert probed["memory.get"]["replays"] is False
    assert probed["knowledge.source.worker_assign_preview"]["replays"] is False


def test_a_revision_without_the_replay_mark_records_none(monkeypatch: Any) -> None:
    """A release from before `Operation.replays` is still probed for the next release's
    notes: the probe records no `replays` there, and the diff then names no change."""
    from server.operations import registry

    class _Op:
        name = "memory.get"
        mcp_tool_name = "loom_memory_get"
        required_role = Role.VIEWER
        budget_p99_ms = 100
        idempotent = True
        audit = False
        read_only = True
        input_model = output_model = pydantic.BaseModel

    monkeypatch.setattr(registry, "ALL_OPERATIONS", [_Op()])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(wire_changelog._PROBE, {})
    old = json.loads(out.getvalue())
    assert "replays" not in old["ops"]["memory.get"]
    new = {"ops": {"memory.get": {**old["ops"]["memory.get"], "replays": False}}}
    assert wire_changelog.diff_snapshots(old, new)["changed"] == {}


def test_a_replay_change_is_named_in_the_release_notes() -> None:
    a = {"build_commit": "aaaa1111", "ops": {"code.draft_doc": {"replays": False}}}
    b = {"build_commit": "bbbb2222", "ops": {"code.draft_doc": {"replays": True}}}
    d = wire_changelog.diff_snapshots(a, b)
    assert d["changed"] == {"code.draft_doc": {"replays": {"from": False, "to": True}}}
    md = wire_changelog.render_markdown(d, a, b)
    assert "- `code.draft_doc`: replays False → True" in md
