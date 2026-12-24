"""How an observation's lifecycle and exclusions are spelled in its tags.

Observations are episodic memory rows; their state lives in tags so every
reader (the capture handler, the crystallize worker, the scrubber) filters on
the same strings. This module owns those strings and the one rule for which
tool calls are observed without content.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Collection, Mapping
from typing import Any

from server.settings import settings

# Crystallize lifecycle lives in tags (episodic rows already carry tags):
# PENDING (just-captured) → READY (flushed at session-end) → DONE (worker
# distilled it). The deferred worker filters on these.
OBSERVATION_TAG = "observation"
CRYSTALLIZE_READY_TAG = "crystallize:ready"
CRYSTALLIZE_DONE_TAG = "crystallize:done"
# An observation OF the memory plane is not a memory. A tool
# call that reads or writes loom itself (the MCP memory/knowledge/search
# tools) carries a memory's value as its input; observing it stores that
# value a second time, outside the key the user can delete (a deleted note
# would come back as a crystallized fact and a session digest). Meta tools (tool discovery, plan
# mode, questions to the user) carry nothing about the task. Both kinds are
# still recorded — the session's step count stays honest — but content-less
# and already DONE, so no distiller reads them.
SELF_REFERENTIAL_TAG = "skipped:self_referential"
SELF_REFERENTIAL_REASON = "self_referential"
# A step whose content matches a blacklist ("Refuse") pattern is recorded the
# same way: the step, not the content.
BLACKLISTED_TAG = "skipped:blacklisted"
BLACKLISTED_REASON = "blacklisted"
# The ids of the tool call an observation stores beside its narrative.
CALL_ID_KEYS = ("tool_use_id", "agent_id", "agent_type")


def step_narrative(kind: str, tool_name: str) -> str:
    """The first line of a step's narrative, and the whole of one stored without content."""
    return f"[{kind}] tool={tool_name}"


def blacklist_texts(value: Mapping[str, Any], tags: Collection[str]) -> tuple[str, ...]:
    """The texts of a stored observation a blacklist pattern is matched against, as its
    request matched them: the narrative, then the call ids. The narrative of a step marked
    self-referential or blacklisted is the step alone (`step_narrative`) and is left out. A
    call with no input, output or error stores the same line unmarked, which is matched. A
    caller may send the marks too, so a narrative with content is matched whatever its tags
    say."""
    ids = tuple(v for k in CALL_ID_KEYS if isinstance(v := value.get(k), str))
    narrative = value.get("narrative")
    step = step_narrative(str(value.get("kind", "")), str(value.get("tool_name", "")))
    marked = SELF_REFERENTIAL_TAG in tags or BLACKLISTED_TAG in tags
    if not isinstance(narrative, str) or (narrative == step and marked):
        return ids
    return (narrative, *ids)


def _skip_patterns() -> list[str]:
    """The tool-name globs `observe.record` stores content-less (setting
    `observe_skip_tools`, comma-separated, case-insensitive fnmatch)."""
    raw = str(settings.observe_skip_tools)
    return [t.strip().lower() for t in raw.split(",") if t.strip()]


def is_self_referential(tool_name: str, patterns: list[str] | None = None) -> bool:
    """True when `tool_name` matches one of the skip globs: loom's own MCP
    tools (`mcp__loom__*`, `loom_memory_*`, ...) and the harness's meta tools."""
    name = (tool_name or "").strip().lower()
    if not name:
        return False
    pats = _skip_patterns() if patterns is None else patterns
    return any(fnmatch.fnmatchcase(name, pat) for pat in pats)
