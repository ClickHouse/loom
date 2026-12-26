"""The speech-to-text outputs under `transcripts/` (its README says where each comes from)
and the recipes of the transcript upload guide that convert them, run as the guide prints
them (docs/guides/transcript-uploads.md)."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable
from functools import cache
from pathlib import Path
from types import FunctionType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "guides" / "transcript-uploads.md"
DIR = Path(__file__).resolve().parent / "transcripts"

Recipe = Callable[[dict[str, Any], str], dict[str, Any]]

# Each JSON output and the guide's function that converts it.
RECIPE_OF = {
    "deepgram.json": "deepgram",
    "assemblyai.json": "assemblyai",
    "assemblyai-identified.json": "assemblyai",
    "whisperx.json": "whisper",
    "ami-es2002b-whisper.json": "whisper",
    "meet.json": "meet",
}
VTT = (
    "zoom.vtt",
    "teams.vtt",
    "teams-beta.vtt",
    "webvtt.vtt",
    "whisperx.vtt",
    "ami-es2002b-whisper.vtt",
    "zoom-recording.vtt",
    "teams-recording.vtt",
)
OUTPUTS = (*RECIPE_OF, *VTT)


@cache
def recipes() -> dict[str, Recipe]:
    """The functions the guide's "Convert a service's output" section defines, by name:
    the imports and definitions of its Python blocks, run as printed. A block's other
    statements, which read and write the user's files, are left out."""
    guide = GUIDE.read_text(encoding="utf-8")
    section = guide.split("\n## Convert a service's output\n", 1)[1].split("\n## ", 1)[0]
    scope: dict[str, Any] = {}
    for block in re.findall(r"```python\n(.*?)```", section, re.DOTALL):
        tree = ast.parse(block)
        kept = (ast.Import, ast.ImportFrom, ast.FunctionDef)
        tree.body = [node for node in tree.body if isinstance(node, kept)]
        exec(compile(tree, str(GUIDE), "exec"), scope)
    return {name: f for name, f in scope.items() if isinstance(f, FunctionType)}


def upload(name: str) -> tuple[str, bytes]:
    """The file name and bytes a user uploads for the output `name`: a `.vtt` file as it
    is, a JSON output converted by its recipe to `<stem>.transcript.json`."""
    data = (DIR / name).read_bytes()
    if name in VTT:
        return name, data
    stem = Path(name).stem
    converted = recipes()[RECIPE_OF[name]](json.loads(data), stem)
    return f"{stem}.transcript.json", json.dumps(converted).encode()
