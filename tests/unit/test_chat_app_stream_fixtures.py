"""The chat app's stream fixtures are the streams of the assistant contract snapshot.

`chat_app/tests/fixtures/streams/<name>.jsonl` holds the stream `<name>` of
`tests/unit/snapshots/assistant_contract.json`, one event per line; a refusal answered
before any event is its one line. The chat app's fake Loom replays them. A snapshot
change fails here until the files are written again from it:

    LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest tests/unit/test_chat_app_stream_fixtures.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "tests/unit/snapshots/assistant_contract.json"
STREAMS = ROOT / "chat_app/tests/fixtures/streams"
UPDATE = os.environ.get("LOOM_UPDATE_CHAT_FIXTURES") == "1"


def _file(stream: list[Any] | dict[str, Any]) -> str:
    events = stream if isinstance(stream, list) else [stream]
    return "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)


def test_each_stream_file_is_the_snapshot_s_stream() -> None:
    streams = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["streams"]
    want = {name: _file(stream) for name, stream in streams.items()}
    if UPDATE:
        for path in STREAMS.glob("*.jsonl"):
            if path.stem not in want:
                path.unlink()
        for name, text in want.items():
            (STREAMS / f"{name}.jsonl").write_text(text, encoding="utf-8")
    have = {path.stem: path.read_text(encoding="utf-8") for path in STREAMS.glob("*.jsonl")}
    assert have == want, (
        "the chat app's stream fixtures differ from the assistant contract: run "
        "LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest "
        "tests/unit/test_chat_app_stream_fixtures.py"
    )
