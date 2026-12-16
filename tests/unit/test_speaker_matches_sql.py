"""The speaker preview's statements on clickhouse-local against the production table
definitions: S7's map keys per bound (address, revision), S0 and S1 over the heads and
maps they join, and S4's sample. Skips without the `clickhouse` binary."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.naming import not_reserved_sql
from server.knowledge.store import speaker_matches as sm
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

RESERVED = "acl-0123456789abcdef01234567"
_DOC_ID = "00000000-0000-0000-0000-000000000001"
_META = '{"ingested_format":"transcript"}'


def _map(
    ns: str, uri: str, revision: int, version: int, keys: list[str], speakers: list[str] = ()
) -> str:
    """A map whose turns are spoken by `speakers`, one turn each."""
    n = len(speakers)
    return (
        "INSERT INTO loom.discussion_turns (org, namespace, source_uri, revision, doc_id, kind, "
        "item_type, time_precision, speaker_keys, turn_speaker, turn_speaker_ref, turn_start_ms, "
        "turn_end_ms, turn_file, turn_said_at, turn_char_start, turn_char_end, turn_permalink, "
        f"turn_confidence, low_confidence, version) VALUES ('acme', '{ns}', '{uri}', {revision}, "
        f"'{_DOC_ID}', 'meeting', 'meeting_transcript', 'turn', {keys!r}, {list(speakers)!r}, "
        f"{[-1] * n}, {[0] * n}, {[0] * n}, {[1] * n}, {['2026-11-03 14:00:00'] * n}, {[0] * n}, "
        f"{[1] * n}, {[''] * n}, {[0.0] * n}, [], {version})"
    )


def _doc(ns: str, uri: str, revision: int, *, deleted: bool = False, tags: list[str] = ()) -> str:
    gone = "now64(3)" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, doc_id, content, metadata, "
        f"tags, version, superseded_at, ingested_at, revision) VALUES ('acme', '{ns}', '{uri}', "
        f"'{_DOC_ID}', 'text', '{_META}', {list(tags)!r}, {revision}, {gone}, now64(3), "
        f"{revision})"
    )


def _rows(setup: list[str], sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return clickhouse_local.run([ddl("discussion_turns"), ddl("documents"), *setup], sql, params)


def test_s7_answers_the_later_version_of_one_revisions_map() -> None:
    rows = _rows(
        [
            _map("eng", "zoom://a", 3, 1, ["name:ana"]),
            _map("eng", "zoom://a", 3, 2, ["email:ana@acme.com"]),
        ],
        sm.OWED_MAP_KEYS,
        {"org": "acme", "ns": "eng", "pairs": [("zoom://a", 3)]},
    )
    assert [(r["source_uri"], int(r["revision"]), r["keys"]) for r in rows] == [
        ("zoom://a", 3, ["email:ana@acme.com"])
    ]


def test_s7_answers_no_row_for_a_revision_with_no_map() -> None:
    rows = _rows(
        [_map("eng", "zoom://a", 2, 1, ["email:ana@acme.com"])],
        sm.OWED_MAP_KEYS,
        {"org": "acme", "ns": "eng", "pairs": [("zoom://a", 3)]},
    )
    assert rows == []


def test_s7_answers_no_row_for_another_addresss_map_at_the_revision() -> None:
    rows = _rows(
        [_map("eng", "zoom://b", 3, 1, ["email:ana@acme.com"])],
        sm.OWED_MAP_KEYS,
        {"org": "acme", "ns": "eng", "pairs": [("zoom://a", 3)]},
    )
    assert rows == []


def test_s0_leaves_reserved_names_out_on_both_legs() -> None:
    assert sm.DISCUSSION_NAMESPACES.count(not_reserved_sql()) == 2
    rows = _rows(
        [
            _map("eng", "zoom://a", 1, 1, ["name:ana"]),
            _map(RESERVED, "zoom://a", 1, 1, ["name:ana"]),
            _doc("ops", "zoom://b", 1),
            _doc(RESERVED, "zoom://b", 1),
        ],
        sm.DISCUSSION_NAMESPACES,
        {"org": "acme", "limit": 10},
    )
    assert [r["namespace"] for r in rows] == ["eng", "ops"]


def test_s1_keeps_a_match_at_an_older_revision_out() -> None:
    setup = [
        _map("eng", "zoom://a", 1, 1, ["email:ana@acme.com"]),
        _map("eng", "zoom://a", 2, 1, ["email:ben@acme.com"]),
        _doc("eng", "zoom://a", 2),
        _map("eng", "zoom://c", 1, 1, ["email:ana@acme.com"]),
        _doc("eng", "zoom://c", 1, deleted=True),
    ]
    params = {"org": "acme", "ns": "eng", "keys": ["email:ana@acme.com"], "limit": 10}
    assert _rows(setup, sm.CANDIDATE_URIS, params) == []
    deleted = _rows(setup, sm.DELETED_CANDIDATE_URIS, params)
    assert [r["source_uri"] for r in deleted] == ["zoom://c"]


@pytest.mark.parametrize("spoken_first", [True, False])
def test_s4_samples_a_document_where_the_label_speaks(spoken_first: bool) -> None:
    """A participant's name is a `name:` key too: a meeting the person only attended
    holds the label with no turn of it, and is no sample while one where it speaks is."""
    label = "name:ana ruiz"
    attended = [
        _map("eng", f"zoom://quiet-{n}", 1, 1, [label, "name:ben"], ["Ben"]) for n in range(3)
    ]
    spoke = [_map("eng", "zoom://spoke", 1, 1, [label], ["Ana  Ruiz "])]
    heads = [
        _doc("eng", uri, 1, tags=["source:Weekly"])
        for uri in ("zoom://quiet-0", "zoom://quiet-1", "zoom://quiet-2", "zoom://spoke")
    ]
    setup = (spoke + attended if spoken_first else attended + spoke) + heads
    params = {"org": "acme", "ns": "eng", "labels": [label], "tags": [], "per_source": 5}
    [row] = _rows(setup, sm.LABEL_COUNTS, params)
    assert (row["source_tag"], row["label"], int(row["items"])) == ("source:Weekly", label, 4)
    assert row["sample"][0] == "zoom://spoke"
