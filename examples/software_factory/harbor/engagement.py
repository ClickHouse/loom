"""What the Loom plugin's hooks added to a coding session, read from the session
transcripts Claude Code keeps in the trial's agent folder.

Claude Code records the context a hook adds as an `attachment` row of the session
transcript: `hook_additional_context` for a hook's JSON `additionalContext`, on any
event, and `hook_success` with the reminder it `rendered` for plain output, which it
adds to the context at SessionStart and UserPromptSubmit only. `claude-code.txt` holds
the SessionStart hook alone, so it cannot count the rest. In a factory trial only the
Loom plugin brings hooks, so every such row is Loom's.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse")
# An item line of a recalled Loom section: `- [<label> by=... date=...] text`. The
# server percent-escapes whitespace and brackets inside a label, so it is one token.
ITEM_LABEL = re.compile(r"^[ \t]*- \[([^\s\]]+)", re.MULTILINE)
# Labels of items that are no memory row: conversation turns, the namespace's guide
# (`guide/<revision>`) and another's, knowledge passages, documents, skills, and the
# memory stack's profile and knowledge lines.
NOT_MEMORY = (
    "session:",
    "guide:",
    "guide/",
    "knowledge:",
    "document:",
    "skill:",
    "profile/",
    "knowledge/",
)
# A relative file path with at least one directory and an extension, followed by an
# optional `:line`, which is not kept. Neither a URL nor a memory label
# (`memory:org/key`) starts one.
CODE_PATH = re.compile(r"(?<![\w./:%-])((?:[\w.-]+/)+[\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]*)(?![\w/])")


def injected_text(row) -> str | None:
    """The context one transcript row shows the model a hook added, else None."""
    if not isinstance(row, dict) or row.get("type") != "attachment":
        return None
    attachment = row.get("attachment")
    if not isinstance(attachment, dict):
        return None
    content = attachment.get("content")
    if attachment.get("type") == "hook_additional_context":
        parts = content if isinstance(content, list) else [content]
        text = "\n".join(part for part in parts if isinstance(part, str))
    elif attachment.get("type") == "hook_success" and row.get("rendered"):
        text = content if isinstance(content, str) else ""
    else:
        return None
    return text or None


def memory_keys(text: str) -> list[str]:
    """The memory rows a recalled section names, in order, by label as the server writes
    it (`namespace/key`, or `layer/key` for a pinned, recent or procedure line of the
    memory stack) less any `memory:` citation prefix."""
    keys = []
    for label in ITEM_LABEL.findall(text):
        label = unquote(label).removeprefix("memory:")
        if "/" in label and not label.startswith(NOT_MEMORY) and label not in keys:
            keys.append(label)
    return keys


def code_paths(text: str) -> list[str]:
    """The repository files a text names, in order; an item's label names none."""
    paths = []
    for path in CODE_PATH.findall(ITEM_LABEL.sub("", text)):
        if path not in paths:
            paths.append(path)
    return paths


def injections(trial: Path) -> list[dict] | None:
    """Each piece of hook context the model received, in transcript order: its event,
    characters, memory keys and code paths. None when the trial kept no transcript,
    so nothing is known; subagents' transcripts count too."""
    root = trial / "agent/sessions/projects"
    files = sorted(root.rglob("*.jsonl")) if root.is_dir() else []
    if not files:
        return None
    found = []
    for path in files:
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            text = injected_text(row)
            if text is None:
                continue
            found.append(
                {
                    # A string key even when the row names no event: a record's
                    # digest sorts its keys, and None does not sort beside a string.
                    "event": row["attachment"].get("hookEvent") or "unknown",
                    "chars": len(text),
                    "memory_keys": memory_keys(text),
                    "code_paths": code_paths(text),
                }
            )
    return found


def engagement(trial: Path, loom_tool_calls: int | None) -> dict:
    """An attempt's Loom engagement: its Loom tool calls with what the hooks added. An
    attempt with neither is `no_loom_use`; one Loom tool call or any hook-added text is
    Loom use, and otherwise it is unknown when either count is."""
    found = injections(trial)
    if found is None:
        return {
            "loom_hook_injections": None,
            "loom_hook_chars": None,
            "loom_hook_by_event": None,
            "loom_hook_memory_keys": None,
            "loom_hook_code_paths": None,
            "loom_hook_context": None,
            "no_loom_use": False if loom_tool_calls else None,
        }
    counts, chars = Counter(), Counter()
    for item in found:
        counts[item["event"]] += 1
        chars[item["event"]] += item["chars"]
    total = sum(chars.values())
    # Hook-added text is Loom use whatever the tool count; without it the count decides.
    no_calls = None if loom_tool_calls is None else loom_tool_calls == 0
    return {
        "loom_hook_injections": len(found),
        "loom_hook_chars": total,
        "loom_hook_by_event": {
            event: {"injections": counts[event], "chars": chars[event]}
            for event in (*HOOK_EVENTS, *sorted(set(counts) - set(HOOK_EVENTS)))
        },
        "loom_hook_memory_keys": sorted({key for item in found for key in item["memory_keys"]}),
        "loom_hook_code_paths": sorted({path for item in found for path in item["code_paths"]}),
        "loom_hook_context": found,
        "no_loom_use": False if total else no_calls,
    }
