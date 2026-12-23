"""The plugin's list of source extensions against the server's parsers.

After a list of callers the plugin's `loom-code-note` hook names the changed source
files the list does not hold (`SOURCE_EXTENSIONS`, lib/code-note.mjs). A file the server
only searches as text holds no call the index could have listed, so each extension names
a language the server parses.
"""

from __future__ import annotations

import re
from pathlib import Path

from server.code.app.index.ingest_parse import detect_lang, fast_tier_langs

_NOTE = (
    Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/lib/code-note.mjs"
).read_text(encoding="utf-8")


def test_the_server_parses_each_source_extension() -> None:
    declared = re.search(r"SOURCE_EXTENSIONS = new Set\((.*?)\);", _NOTE, re.DOTALL)
    assert declared
    extensions = re.findall(r"\.\w+(?=[ \"])", declared[1])
    assert {".py", ".ts", ".go", ".proto"} <= set(extensions)
    parsed = fast_tier_langs()
    assert [e for e in extensions if detect_lang(f"src/file{e}", b"") not in parsed] == []
