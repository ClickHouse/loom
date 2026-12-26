"""The dashboard's words for an audio or video job follow the server's codes: `WAIT_CODES` in
frontend/src/lib/fileIngest.ts lists `media.Waits`, so Add document shows every wait with
the code `knowledge.ingest_status` reports and goes on following the job, and `LOST_LABEL`
words each of `MEDIA_LOST`, so no raw value of `coverage.lost` reaches a person.
`MEDIA_CODE_LABEL` in frontend/src/lib/knowledgeSources.ts labels every code a source's
media job may end with, so a source's `transcription_failed:<code>` reason is worded, and
the recording form's transcription notice is the server's word for word. The
transcription options' bounds and language pattern in frontend/src/lib/transcription.ts
are `knowledge.ingest`'s, so the dialog refuses before sending exactly what the server
would refuse."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.api.models_knowledge import KnowledgeIngestTranscription
from server.knowledge.app import ingest_run
from server.knowledge.domain import recording_scope
from server.knowledge.domain.extract.artifact import MEDIA_LOST
from server.knowledge.domain.media import BOUND_CODES, CODE_TEXT, Waits

FRONTEND_LIB = Path(__file__).resolve().parents[2] / "frontend/src/lib"
FILE_INGEST = FRONTEND_LIB / "fileIngest.ts"
TRANSCRIPTION = FRONTEND_LIB / "transcription.ts"
KNOWLEDGE_SOURCES = FRONTEND_LIB / "knowledgeSources.ts"


def _declared(pattern: str, source: Path = FILE_INGEST) -> str:
    m = re.search(pattern, source.read_text(), re.S)
    assert m, f"{pattern!r} not found in frontend/src/lib/{source.name}"
    return m.group(1)


def test_the_dashboards_wait_codes_are_the_servers() -> None:
    body = _declared(r"export const WAIT_CODES\b[^=]*= new Set\(\[(.*?)\]\);")
    assert sorted(re.findall(r'"(\w+)"', body)) == sorted(Waits)


def test_the_dashboard_words_each_value_a_transcript_may_lose() -> None:
    body = _declared(r"export const LOST_LABEL\b[^=]*= \{(.*?)\};")
    assert sorted(re.findall(r"^\s*(\w+):", body, re.M)) == sorted(MEDIA_LOST)


def test_the_dashboard_labels_each_code_a_source_media_job_ends_with() -> None:
    """Every code with a text, the bound codes, and the run's own ends, its catch-all
    `internal` included; `retrying` is no end: the job is open again."""
    body = _declared(r"export const MEDIA_CODE_LABEL\b[^=]*= \{(.*?)\};", KNOWLEDGE_SOURCES)
    ends = set(CODE_TEXT) | BOUND_CODES | (set(ingest_run._SOURCE_TEXT) - {"retrying"})
    assert sorted(re.findall(r"^\s*(\w+):", body, re.M)) == sorted(ends)


def test_the_recording_forms_transcription_notice_is_the_servers() -> None:
    body = _declared(r"export const TRANSCRIBE_NOTICE =\s*(\".*?\");", KNOWLEDGE_SOURCES)
    assert body == f'"{recording_scope.TRANSCRIBE_NOTICE}"'


def test_the_dashboards_transcription_bounds_are_the_servers() -> None:
    fields = KnowledgeIngestTranscription.model_json_schema()["properties"]
    declared = {
        name: _declared(rf"export const {name} = (.*?);", TRANSCRIPTION)
        for name in ("VOCABULARY_MAX", "VOCABULARY_WORD_MAX", "LANGUAGE_TAG")
    }
    assert declared == {
        "VOCABULARY_MAX": str(fields["vocabulary"]["maxItems"]),
        "VOCABULARY_WORD_MAX": str(fields["vocabulary"]["items"]["maxLength"]),
        "LANGUAGE_TAG": f"/{fields['language']['pattern']}/",
    }
