"""The streams the fake Loom replays are the assistant contract's own.

`fixtures/streams/<name>.jsonl` holds the stream `<name>` of Loom's contract snapshot,
`tests/unit/snapshots/assistant_contract.json`, one event per line; a refusal answered
before any event is its one line. Each file equals its snapshot stream, so it keeps the
event order the snapshot's owning test checks. Loom's unit suite holds the same and
writes the files again from the snapshot, from the repository root:

    LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest \\
        tests/unit/test_chat_app_stream_fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SNAPSHOT = (
    Path(__file__).resolve().parents[2] / "tests" / "unit" / "snapshots" / "assistant_contract.json"
)
STREAMS = Path(__file__).parent / "fixtures" / "streams"


def _file(stream: list[Any] | dict[str, Any]) -> str:
    events = stream if isinstance(stream, list) else [stream]
    return "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)


def test_each_stream_file_is_the_snapshot_s_stream() -> None:
    streams = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["streams"]
    want = {name: _file(stream) for name, stream in streams.items()}
    have = {path.stem: path.read_text(encoding="utf-8") for path in STREAMS.glob("*.jsonl")}
    assert have == want, (
        "the chat app's stream fixtures differ from the assistant contract: from the "
        "repository root, run LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest "
        "tests/unit/test_chat_app_stream_fixtures.py"
    )
