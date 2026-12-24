"""A person's reach into the pages of a page store: the preview's candidate statements find
a page whose turn map names the person by their upstream id, though the page is no
meeting, and the loader reads such a page by its stored map alone, never by `Name: text`
paragraphs of its prose. The statements run on clickhouse-local against the production
table definitions and skip without the `clickhouse` binary; the loader runs on fakes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import discussion_reads
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, speaker_key
from server.knowledge.store import documents as documents_store
from server.knowledge.store import speaker_matches as sm
from server.knowledge.store.documents import DocumentRow
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, ddl

ORG, NS = "acme", "eng"
_DOC_ID = "00000000-0000-0000-0000-000000000001"
BO = "u-bo-0001"
BO_KEY = speaker_key("uid", f"notion:{BO}")
PLAIN = {"source_kind": "notion", "source_item_type": "other_document"}
MEETING = {"source_kind": "notion", "source_item_type": "meeting_transcript"}
THREAD = {"source_kind": "slack", "source_item_type": "slack_thread"}
TRANSCRIPT = {"ingested_format": "transcript", "source_kind": "recording"}
DRIVE = {"source_kind": "gdrive", "ingested_format": "gdoc"}

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _map_row(uri: str, revision: int, keys: list[str]) -> str:
    return (
        "INSERT INTO loom.discussion_turns (org, namespace, source_uri, revision, doc_id, kind, "
        "item_type, time_precision, speaker_keys, turn_speaker, turn_speaker_ref, turn_start_ms, "
        "turn_end_ms, turn_file, turn_said_at, turn_char_start, turn_char_end, turn_permalink, "
        f"turn_confidence, low_confidence, version) VALUES ('{ORG}', '{NS}', '{uri}', {revision}, "
        f"'{_DOC_ID}', 'meeting', 'other_document', 'section', {keys!r}, [''], [1], [0], [0], "
        "[0], ['2026-11-03 14:00:00'], [0], [5], [''], [0.0], [], 1)"
    )


def _doc_row(uri: str, revision: int, metadata: dict[str, str]) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, doc_id, title, content, "
        f"metadata, tags, version, superseded_at, ingested_at, revision) VALUES ('{ORG}', "
        f"'{NS}', '{uri}', '{_DOC_ID}', 'Runbook', 'text', '{json.dumps(metadata)}', [], "
        f"{revision}, NULL, now64(3), {revision})"
    )


def _rows(setup: list[str], sql: str, **params: Any) -> list[dict[str, Any]]:
    return clickhouse_local.run(
        [ddl("discussion_turns"), ddl("documents"), *setup],
        sql,
        {"org": ORG, "ns": NS, "keys": [BO_KEY], "limit": 10, **params},
    )


@needs_clickhouse
def test_a_page_whose_map_names_the_person_is_a_candidate_though_no_meeting() -> None:
    setup = [
        _doc_row("https://pages.example.com/plain", 2, PLAIN),
        _map_row("https://pages.example.com/plain", 2, [BO_KEY]),
        _doc_row("https://pages.example.com/meeting", 1, MEETING),
        _map_row("https://pages.example.com/meeting", 1, [BO_KEY]),
        _doc_row("slack://thread/1", 1, THREAD),
        _map_row("slack://thread/1", 1, [BO_KEY]),
        _doc_row("zoom://meeting/1", 1, TRANSCRIPT),
        _map_row("zoom://meeting/1", 1, [BO_KEY]),
        # A map on a document that is neither a discussion nor a page's is not followed.
        _doc_row("drive://file/1", 1, DRIVE),
        _map_row("drive://file/1", 1, [BO_KEY]),
    ]
    found = [r["source_uri"] for r in _rows(setup, sm.CANDIDATE_URIS)]
    assert found == [
        "https://pages.example.com/meeting",
        "https://pages.example.com/plain",
        "slack://thread/1",
        "zoom://meeting/1",
    ]
    [count] = _rows(setup, sm.CANDIDATE_COUNT)
    assert int(count["n"]) == 4


@needs_clickhouse
def test_a_page_without_a_map_is_no_discussion_awaiting_one() -> None:
    """Fails when a plain page with no map is counted as a discussion owed a map: no
    backfill would ever write one, so the preview would wait on it for good."""
    setup = [
        _doc_row("https://pages.example.com/plain", 1, PLAIN),
        _doc_row("zoom://meeting/1", 1, TRANSCRIPT),
    ]
    found = _rows(setup, sm.PENDING_URIS)
    assert [r["source_uri"] for r in found] == ["zoom://meeting/1"]


def _row(uri: str, metadata: dict[str, str], content: str, revision: int = 1) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=_DOC_ID,
        title="Runbook",
        content=content,
        metadata=json.dumps(metadata),
        version=1,
        ingested_at=datetime(2026, 11, 3, tzinfo=UTC),
        revision=revision,
    )


def _block_map(text: str) -> TurnMap:
    """A page's map: one block run of Bo's over the whole text."""
    return TurnMap(
        kind="meeting",
        item_type="other_document",
        item_time=None,
        time_precision="section",
        recording_start=None,
        recording_link="",
        topic="Runbook",
        participants=(Participant("", "", BO, store_kind="notion"),),
        turns=(Turn(1, "", 0, None, None, None, 0, len(text), "", None, author_kind="person"),),
        low_confidence=(),
        confidence_available=False,
    )


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The rows and stored maps `load_current` reads, and each text it parsed."""
    world: dict[str, Any] = {"rows": [], "maps": {}, "parsed": []}

    async def get_many_by_uris(org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        return [r for r in world["rows"] if r.source_uri in uris]

    async def turn_maps(
        org: str, ns: str, pairs: list[tuple[str, int]]
    ) -> dict[tuple[str, int], TurnMap]:
        return {p: world["maps"][p] for p in pairs if p in world["maps"]}

    real = docs._parsed_map

    def parsed(text: str, item_time: datetime | None) -> TurnMap | None:
        world["parsed"].append(text)
        return real(text, item_time)

    monkeypatch.setattr(documents_store, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
    monkeypatch.setattr(docs, "_parsed_map", parsed)
    return world


async def test_a_page_loads_with_its_stored_map(loaded: dict[str, Any]) -> None:
    text = "Restart the export worker first."
    uri = "https://pages.example.com/plain"
    loaded["rows"] = [_row(uri, PLAIN, text)]
    loaded["maps"] = {(uri, 1): _block_map(text)}
    found = await docs.load_current(ORG, NS, [uri])
    assert found[uri].turn_map == _block_map(text)
    assert BO_KEY in found[uri].turn_map.speaker_keys()
    assert loaded["parsed"] == []


async def test_a_page_with_no_stored_map_is_skipped_and_its_prose_never_read_as_turns(
    loaded: dict[str, Any],
) -> None:
    """Fails when a page with no map is read by its `Name: text` paragraphs: a wiki's
    prose would be taken for a person's turns and rewritten."""
    uri = "https://pages.example.com/plain"
    loaded["rows"] = [_row(uri, PLAIN, "Ana: hello\n\nBo: the export runs nightly.")]
    assert await docs.load_current(ORG, NS, [uri]) == {}
    assert loaded["parsed"] == []


async def test_a_transcript_with_no_map_is_still_read_from_its_text(
    loaded: dict[str, Any],
) -> None:
    text = "Ana: hello\n\nBo: hi"
    loaded["rows"] = [_row("zoom://meeting/1", TRANSCRIPT, text)]
    found = await docs.load_current(ORG, NS, ["zoom://meeting/1"])
    assert [t.speaker for t in found["zoom://meeting/1"].turn_map.turns] == ["Ana", "Bo"]
    assert loaded["parsed"] == [text]
