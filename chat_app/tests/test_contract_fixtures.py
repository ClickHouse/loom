"""The streams the fake Loom replays are the assistant contract's own, and the bounds on
what the app sends are its.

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
from typing import get_args

from fake_loom import STREAMS, stream_events
from loom_chat_app import limits, threads

SNAPSHOT = (
    Path(__file__).resolve().parents[2] / "tests" / "unit" / "snapshots" / "assistant_contract.json"
)


def test_each_stream_file_is_the_snapshot_s_stream() -> None:
    streams = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["streams"]
    want = {name: s if isinstance(s, list) else [s] for name, s in streams.items()}
    have = {
        path.stem: stream_events(path.read_text(encoding="utf-8"))
        for path in STREAMS.glob("*.jsonl")
    }
    assert have == want, (
        "the chat app's stream fixtures differ from the assistant contract: from the "
        "repository root, run LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest "
        "tests/unit/test_chat_app_stream_fixtures.py"
    )


def test_the_bounds_and_labels_of_what_the_app_sends_are_the_contract_s() -> None:
    asked = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["op"]["input"]
    message = asked["$defs"]["AssistantMessage"]["properties"]
    assert limits.MAX_MESSAGE_CHARS == asked["properties"]["question"]["maxLength"]
    assert limits.MAX_MESSAGE_CHARS == message["content"]["maxLength"]
    assert threads.NAME_CHARS == message["name"]["maxLength"]
    assert limits.MAX_HISTORY == asked["properties"]["history"]["maxItems"]
    # Loom refuses a speaker it does not know, which would fail every follow-up.
    [speakers] = [s["enum"] for s in message["speaker"]["anyOf"] if "enum" in s]
    assert set(get_args(threads.Speaker)) == set(speakers)


def test_a_line_separator_inside_a_string_stays_in_its_event() -> None:
    # Unescaped, as the writer leaves them: each is a line break to str.splitlines().
    events = [{"text": "a\u2028b"}, {"text": "c\u2029d\u0085e"}]
    text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
    assert "\u2028" in text
    assert stream_events(text) == events
