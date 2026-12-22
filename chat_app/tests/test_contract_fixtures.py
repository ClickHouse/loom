"""The streams the fake Loom replays are the assistant contract's own.

`fixtures/streams/<name>.jsonl` holds the stream `<name>` of Loom's contract snapshot,
`tests/unit/snapshots/assistant_contract.json`, one event per line; a refusal answered
before any event is its one line. A snapshot change fails here until the files are
written again from it:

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


def _snapshot() -> dict[str, Any]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _file(stream: list[Any] | dict[str, Any]) -> str:
    events = stream if isinstance(stream, list) else [stream]
    return "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)


def _kind(event: Any) -> str:
    if event == "[DONE]":
        return event
    if "error" in event:
        return "error"
    return "mirrored" if event.get("mirrored") is True else str(event["object"])


def test_each_stream_file_is_the_snapshot_s_stream() -> None:
    want = {name: _file(stream) for name, stream in _snapshot()["streams"].items()}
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


def test_each_stream_keeps_the_contract_event_order() -> None:
    """Events come phase by phase; an error event ends a failed stream, which sends no
    completion, and an answered one ends with its citations, completion and `[DONE]`."""
    order = _snapshot()["chat"]["event_order"]
    phase = {name: i for i, names in enumerate(order) for name in names}
    for path in sorted(STREAMS.glob("*.jsonl")):
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if len(events) == 1 and "status" in events[0]:
            continue  # refused before any event
        kinds = [_kind(e) for e in events]
        failed = kinds[-1] == "error"
        assert kinds.count("error") == int(failed), path.name
        phases = [phase[k] for k in (kinds[:-1] if failed else kinds)]
        assert phases == sorted(phases), (path.name, kinds)
        assert ("loom.done" in kinds) is not failed, path.name
        if not failed:
            assert kinds[-3:] == ["loom.citations", "loom.done", "[DONE]"], path.name
