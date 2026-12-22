"""The streams the fake Loom replays are the assistant contract's own.

`fixtures/streams/<name>.jsonl` holds the stream `<name>` of Loom's contract snapshot,
`tests/unit/snapshots/assistant_contract.json`, one event per line; a refusal answered
before any event is its one line. Each file equals its snapshot stream, so it keeps the
event order the snapshot's owning test checks. A snapshot change fails here until the
files are written again from it:

    LOOM_UPDATE_CHAT_FIXTURES=1 chat_app/.venv/bin/python -m pytest -q \\
        chat_app/tests/test_contract_fixtures.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

SNAPSHOT = (
    Path(__file__).resolve().parents[2] / "tests" / "unit" / "snapshots" / "assistant_contract.json"
)
STREAMS = Path(__file__).parent / "fixtures" / "streams"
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
        "LOOM_UPDATE_CHAT_FIXTURES=1 chat_app/.venv/bin/python -m pytest -q "
        "chat_app/tests/test_contract_fixtures.py"
    )
