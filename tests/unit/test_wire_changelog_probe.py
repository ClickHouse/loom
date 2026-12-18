"""scripts/codegen/wire_changelog.py's registry probe reads the operation
registry where it lives: the release notes' wire diff depends on it. The probe
runs in process here; tests/integration/test_wire_changelog_snapshot.py runs it
against an archived revision."""

from __future__ import annotations

import contextlib
import io
import json

from scripts.codegen import wire_changelog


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
