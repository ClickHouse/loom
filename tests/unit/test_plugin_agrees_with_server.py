"""The coding-agent plugin's own defaults and its memory skill's receipt text,
against the server they talk to.

The plugin holds two of the server's constants on its side, to save a request
the server would refuse or store empty, and its `loom-memory` skill tells an
agent how to read a `memory.set` receipt. The server is the reference for all
three: each test reads the plugin's file and the server's model or setting.
"""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_crud import MemorySetOutput
from server.settings import Settings

PLUGIN = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin"
SKILL = PLUGIN / "skills" / "loom-memory"
# The values `MemorySetOutput.status` takes where the write path sets it.
RECEIPT_STATUSES = {"active", "duplicate", "proposed"}
# A merge answers these too and writes nothing at the requested key, so a
# receipt passage that names one reads a merge as a saved row.
MERGE_ALSO_ANSWERS = {"memory_id", "version"}
# `name` or `name: value`, as the skill writes a field of the receipt.
_FIELD = re.compile(r"([a-z_]+)(?:: (\w+))?")


def test_the_plugin_skip_list_is_the_servers_default() -> None:
    """Fails when the tools the capture hook does not observe differ from the
    server's `observe_skip_tools` default: a tool only the server skips costs a
    request whose observation is stored with no content."""
    source = (PLUGIN / "lib" / "after-tool.mjs").read_text(encoding="utf-8")
    constant = re.search(r"const DEFAULT_SKIP_TOOLS =(.*?);", source, re.DOTALL)
    assert constant, "lib/after-tool.mjs no longer defines DEFAULT_SKIP_TOOLS"
    plugin = "".join(re.findall(r'"([^"]*)"', constant.group(1))).split(",")

    assert plugin == Settings.model_fields["observe_skip_tools"].default.split(",")


def test_the_plugin_budget_bounds_are_the_ops() -> None:
    """Fails when the session-start hook clamps `LOOM_CONTEXT_TOKEN_BUDGET` to
    another range than `context.pack` takes for `token_budget`: the op refuses
    a value outside its range, and the session starts with no primer."""
    source = (PLUGIN / "hooks" / "loom-session-start.mjs").read_text(encoding="utf-8")
    clamp = re.search(r'envNumber\(\s*"LOOM_CONTEXT_TOKEN_BUDGET",\s*(\d+),\s*\{([^}]*)\}', source)
    assert clamp, "the session-start hook no longer clamps LOOM_CONTEXT_TOKEN_BUDGET"
    fallback = int(clamp.group(1))
    bounds = {name: int(value) for name, value in re.findall(r"(\w+):\s*(\d+)", clamp.group(2))}

    limits = ContextPackInput.model_fields["token_budget"].metadata
    ge = next(m.ge for m in limits if hasattr(m, "ge"))
    le = next(m.le for m in limits if hasattr(m, "le"))
    assert bounds == {"min": ge, "max": le}
    # An unset variable is sent as the fallback, which nothing clamps.
    assert ge <= fallback <= le


def _receipt_passages() -> dict[str, str]:
    """The passages of the memory skill that say how to read a `memory.set` receipt."""
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    reference = (SKILL / "reference.md").read_text(encoding="utf-8")
    found = {
        "SKILL.md, the receipt bullet": re.search(
            r"^- Read the receipt:.*?(?=^- )", skill, re.DOTALL | re.MULTILINE
        ),
        "reference.md, the receipt bullets": re.search(
            r"^## Reading what Loom hands back\n(.*?)(?=^- \*\*A moved key)",
            reference,
            re.DOTALL | re.MULTILINE,
        ),
        'reference.md, the "Saved" line': re.search(r'^- "Saved" → .*$', reference, re.MULTILINE),
    }
    missing = [name for name, match in found.items() if match is None]
    assert not missing, f"the memory skill no longer has: {missing}"
    return {name: match.group(0) for name, match in found.items() if match}


def test_the_memory_skill_names_only_receipt_fields_and_statuses() -> None:
    """Fails when the skill's receipt text names a field `MemorySetOutput` does
    not have, or a `status` no receipt carries (`conflicted` is a row's later
    state, never a receipt's): an agent then reads a write as saved, or waits
    for a status that never comes. Fails too when a passage does not name
    `noop`, or names `memory_id` or `version`: a merge answers both and writes
    nothing at the requested key, and a passage can name `noop` for the merge
    and still read saved from those two."""
    for where, text in _receipt_passages().items():
        named = [m for token in re.findall(r"`([^`]+)`", text) if (m := _FIELD.fullmatch(token))]
        assert named, f"{where} names no field of the receipt"
        names = {m.group(1) for m in named}
        assert "noop" in names, f"{where} does not read saved from noop"
        assert not names & MERGE_ALSO_ANSWERS, (
            f"{where} reads saved from a field a merge also answers: "
            f"{sorted(names & MERGE_ALSO_ANSWERS)}"
        )
        for field in named:
            name, value = field.groups()
            assert name in MemorySetOutput.model_fields, f"{where}: `{field.group(0)}`"
            if name == "status" and value:
                assert value in RECEIPT_STATUSES, f"{where}: `{field.group(0)}`"
