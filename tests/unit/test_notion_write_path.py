"""One page from the store to what Loom keeps of it: the sync turn reads its blocks and
properties, composes the copy and writes it through `native_write`; the upsert carries
every field below, and the page's turn map becomes the `discussion_turns` row below at the
document's key and identity, which reads back as the same map. Over the page store world
of test_notion_source_sync and the recording ClickHouse client."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from server.core.hashing import sha256_text
from server.knowledge.store import discussion_turns
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_notion_source_sync import (
    NS,
    ORG,
    PAGE,
    _only_the_page,
    _para,
    _rt,
    _run,
    _Store,
    _uri,
)
from tests.unit.test_notion_source_sync import world as world  # the fixture

ANA = {"object": "user", "id": "a0000001-aaaa-4aaa-8aaa-000000000001"}
BOT = {"object": "user", "id": "d0000004-dddd-4ddd-8ddd-000000000004", "type": "bot"}


def _written(world: _Store) -> dict[str, Any]:
    _only_the_page(world)
    world.pages[PAGE] |= {
        "created_by": ANA,
        "properties": {
            "Name": {"id": "title", "type": "title", "title": _rt("Design notes")},
            "Stage": {"id": "st", "type": "select", "select": {"name": "Draft"}},
            # A value with nothing a tag keeps: dropped, and counted on the copy.
            "Owner": {"id": "ow", "type": "select", "select": {"name": " , "}},
        },
    }
    world.blocks[PAGE] = [
        _para("Ana drafts the plan.", id="b1", created_by=ANA, last_edited_by=BOT),
        {"type": "pdf", "pdf": {}, "id": "b2", "created_by": ANA},
        _para("Build status: green.", id="b3", created_by=BOT, last_edited_by=BOT),
    ]
    _run()
    return world.docs[_uri(world, PAGE)]


def test_the_upsert_carries_every_field_of_the_page_s_copy(world: _Store) -> None:
    doc = _written(world)
    content = "Ana drafts the plan.\n\nBuild status: green."
    uri = _uri(world, PAGE)
    assert doc["input"].model_dump() == {
        "audience": None,
        "include_per_item": None,
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "content": content,
        "title": "Design notes",
        "description": "Ana drafts the plan.",
        "tags": ["source-kind:design_doc", "source:wiki", "state:draft", "prop-stage:draft"]
        + ["repo:abc"],
        "metadata": {
            "source_kind": "notion",
            "source_name": "wiki",
            "source_revision": "2026-01-01T00:00:00.000Z",
            "ingested_from": PAGE,
            "ingested_format": "blocks",
            "source_item_type": "other_document",
            "source_status": "current",
            "read_at": "2026-03-01T00:00:00.000Z",
            "text_sha256": sha256_text(f"Design notes\n{content}\n{json.dumps({'pdf': 1})}"),
            "skipped_blocks": {"pdf": 1},
            "dropped": {"value_empty": 1},
        },
        "source_link": uri,
        "source_modified_at": "2026-01-01T00:00:00+00:00",
        "original_bytes_b64": None,
        "original_filename": "",
        "blob_content_type": "",
        "agent": "",
        "session_id": "",
        "source_class": "imported",
        "author_kind": "",
        "evidence_class": None,
        "expected_revision": None,
        "derived_from": None,
        "replaces": None,
        "decisions": [],
        "change_note": "",
        "expected_draft_sha256": None,
        "labels": None,
        "derived_from_run": "",
        "derived_from_complete": False,
        "per_item_outcome": "auto",
    }
    assert json.loads(world.states["wiki"]["detail"])["skipped_blocks"] == {"pdf": 1}


def test_the_turn_map_is_stored_at_the_document_s_key_and_reads_back(
    world: _Store, monkeypatch: Any
) -> None:
    turn_map = _written(world)["turn_map"]
    uri = _uri(world, PAGE)
    owner = DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id="d-1",
        content="",
        version=1,
        ingested_at="2026-03-01T00:00:00",
        agent="sync",
        revision=3,
    )
    ch = RecordingCH()
    monkeypatch.setattr(discussion_turns.time, "time_ns", lambda: 7)
    asyncio.run(discussion_turns.write_turn_maps([(owner, turn_map)], ch=ch))
    [row] = ch.inserted("discussion_turns")
    people = [
        {"name": "", "email": "", "store_id": ANA["id"], "store_kind": "notion"},
        {"name": "", "email": "", "store_id": BOT["id"], "non_human": True}
        | {"store_kind": "notion", "edits_unattributed": True},
    ]
    assert row == {
        "org": ORG,
        "namespace": NS,
        "agent": "sync",
        "user_id": "-",
        "session_id": "-",
        "source_uri": uri,
        "revision": 3,
        "doc_id": "d-1",
        "kind": "meeting",
        "item_type": "other_document",
        "item_time": None,
        "time_precision": "section",
        "recording_start": None,
        "recording_link": "",
        "recording_files": 0,
        "topic": "Design notes",
        "participants": json.dumps(people),
        "participant_emails": [],
        "speaker_keys": [f"uid:notion:{ANA['id']}", f"uid:notion:{BOT['id']}"],
        "person_keys": [],  # the map holds no verified identity of either participant
        "confidence_available": 0,
        "turn_speaker": ["", ""],
        "turn_speaker_ref": [0, 1],
        "turn_start_ms": [-1, -1],
        "turn_end_ms": [-1, -1],
        "turn_file": [0, 0],
        "turn_said_at": [None, None],
        "turn_char_start": [0, 22],
        "turn_char_end": [20, 42],
        "turn_permalink": ["", ""],
        "turn_confidence": row["turn_confidence"],  # NaN, which equals nothing
        "turn_author_kind": ["person", "bot"],
        "turn_kind": [],
        "low_confidence": [],
        "version": 7,
    }
    assert len(row["turn_confidence"]) == 2
    assert all(c != c for c in row["turn_confidence"])  # NaN: no confidence
    assert discussion_turns.turn_map_of(row, with_turns=True) == turn_map
