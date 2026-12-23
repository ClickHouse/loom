"""The streams the fake Loom replays are the assistant contract's own.

`fixtures/streams/<name>.jsonl` holds the stream `<name>` of Loom's contract snapshot,
`tests/unit/snapshots/assistant_contract.json`, one event per line; a refusal answered
before any event is its one line. Each file holds its snapshot stream's events, so it
keeps the event order the snapshot's owning test checks. This check compares parsed
events: a byte-only difference, such as key order or spacing, or a value Python counts
as equal (`false` for `0`, `0.0` for `0`), is caught only by Loom's
`tests/unit/test_chat_app_stream_fixtures.py`, which holds the files' bytes and writes
them again from the snapshot, from the repository root:

    LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest \\
        tests/unit/test_chat_app_stream_fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path

SNAPSHOT = (
    Path(__file__).resolve().parents[2] / "tests" / "unit" / "snapshots" / "assistant_contract.json"
)
STREAMS = Path(__file__).parent / "fixtures" / "streams"


def test_each_stream_file_is_the_snapshot_s_stream() -> None:
    streams = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["streams"]
    want = {name: s if isinstance(s, list) else [s] for name, s in streams.items()}
    # Split at "\n" only: splitlines() also breaks at U+2028, U+2029 and U+0085, which
    # the writer leaves unescaped inside strings.
    have = {
        path.stem: [
            json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line
        ]
        for path in STREAMS.glob("*.jsonl")
    }
    assert have == want, (
        "the chat app's stream fixtures differ from the assistant contract: from the "
        "repository root, run LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest "
        "tests/unit/test_chat_app_stream_fixtures.py"
    )
