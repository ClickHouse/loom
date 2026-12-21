"""The dashboard's words for an audio or video job follow the server's codes: `WAIT_CODES` in
frontend/src/lib/fileIngest.ts lists `media.Waits`, so Add document shows every wait with
the code `knowledge.ingest_status` reports and goes on following the job, and `LOST_LABEL`
words each of `MEDIA_LOST`, so no raw value of `coverage.lost` reaches a person."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain.extract.artifact import MEDIA_LOST
from server.knowledge.domain.media import Waits

FILE_INGEST = Path(__file__).resolve().parents[2] / "frontend/src/lib/fileIngest.ts"


def _declared(pattern: str) -> str:
    m = re.search(pattern, FILE_INGEST.read_text(), re.S)
    assert m, f"{pattern!r} not found in frontend/src/lib/fileIngest.ts"
    return m.group(1)


def test_the_dashboards_wait_codes_are_the_servers() -> None:
    body = _declared(r"export const WAIT_CODES\b[^=]*= new Set\(\[(.*?)\]\);")
    assert sorted(re.findall(r'"(\w+)"', body)) == sorted(Waits)


def test_the_dashboard_words_each_value_a_transcript_may_lose() -> None:
    body = _declared(r"export const LOST_LABEL\b[^=]*= \{(.*?)\};")
    assert sorted(re.findall(r"^\s*(\w+):", body, re.M)) == sorted(MEDIA_LOST)
