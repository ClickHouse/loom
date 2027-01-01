"""The tags a read serves of a `high` decision it serves without its value: none of its
people tags (`decision:owner:<key>`, `decision:maker:<key>`), which name its owner and
its decision maker as its value does, and every other tag. A row that is not `high`, and
a read that serves the value, serve the tags whole."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.tag_sql import TagFilter
from server.memory.api.models_crud import MemoryListInput
from server.memory.app.past_time import HistoryGuard, KeyAnswer
from server.memory.domain.past_time import Decision
from server.memory.store.history import HistoryVersion
from server.memory.store.rows import MemoryRow

OWNER = "decision:owner:ka"
TAGS = ["decision", OWNER, "deploy", "Decision:Maker:kb"]
OTHERS = ["decision", "deploy"]
# The key of `_version`, under the name it is held under.
KEY = ("n", ("bot", "-", "-", "decision:k"))


def _stored(sensitivity: str = "", **over: Any) -> MemoryRow:
    return MemoryRow(
        org="o",
        namespace="n",
        agent="bot",
        user_id="-",
        session_id="-",
        memory_key="decision:k",
        memory_type="decision",
        pinned=False,
        expires_at=None,
        value="Decided to ship on Tuesday.",
        confidence=1,
        version=1,
        created_at=datetime(2026, 1, 1),
        memory_id="00000000-0000-4000-8000-000000000001",
        tags=TAGS,
        sensitivity=sensitivity,
        **over,
    )


def test_the_helper_keeps_every_tag_outside_the_people_family() -> None:
    """Fails when a people tag is kept in any case of its prefix, a tag that only starts
    like one is dropped, or the order changes."""
    from server.memory.domain.decision_schema import is_people_tag, without_people_tags

    tags = [*TAGS, "decision:owner", "owner:ka", "decision:outcome-known", "DECISION:OWNER:x"]
    assert without_people_tags(tags) == [
        *OTHERS,
        "decision:owner",
        "owner:ka",
        "decision:outcome-known",
    ]
    assert without_people_tags(None) == [] and without_people_tags(()) == []
    assert [is_people_tag(t) for t in TAGS] == [False, True, False, True]


@pytest.mark.parametrize(
    ("key_high", "label", "served"),
    [
        (True, "", OTHERS),  # `high` in another version of the key
        (False, "high", OTHERS),
        (False, "medium", TAGS),
        (False, "", TAGS),
    ],
)
def test_a_list_at_another_time_serves_no_people_tag_of_a_high_key(
    key_high: bool, label: str, served: list[str]
) -> None:
    """Fails when a list at another time serves a people tag of a key that is `high` in
    any version, which it lists without its value, or drops a tag of any other key."""
    from server.memory.app.past_time_list import _entry

    row = _stored(label)
    entry = _entry(KeyAnswer(Decision("value", row), high=key_high), row, 200)
    assert entry.tags == served
    assert (entry.value is None) is (served == OTHERS)


@pytest.mark.parametrize(
    ("tags", "high", "kept"),
    [
        ([OWNER], True, False),
        (["deploy", "DECISION:MAKER:KB"], True, False),
        ([OWNER], False, True),
        (["deploy"], True, True),
    ],
)
def test_a_list_at_another_time_keeps_no_high_key_under_a_people_tag(
    tags: list[str], high: bool, kept: bool
) -> None:
    """Fails when the `tags` filter of a list at another time keeps a `high` key by a
    people tag, or drops it under a tag that names no person."""
    from server.memory.app.past_time_list import _matches

    asked = MemoryListInput(org="o", namespace="n", agent="*", tags=tags)
    tag_filter = TagFilter(tuple(tags), "folded_any")
    assert _matches(asked, tag_filter, _stored(), high=high) is kept


def _version(**over: Any) -> HistoryVersion:
    return HistoryVersion.from_row(
        {
            "memory_id": "m",
            "version": 7,
            "value": "Decided to ship on Tuesday.",
            "confidence": 1.0,
            "source_trace": "",
            "source_class": "",
            "namespace": "n",
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "created_at": datetime(2026, 1, 1),
            "tags": TAGS,
            **over,
        }
    )


@pytest.mark.parametrize(
    ("high_key", "over", "served"),
    [
        # A version served with its text is read in a read the history audits.
        (True, {}, TAGS),
        (True, {"redacted_at": datetime(2026, 2, 1)}, OTHERS),
        (False, {"redacted_at": datetime(2026, 2, 1)}, TAGS),
    ],
)
def test_a_history_row_without_its_text_serves_no_people_tag_of_a_high_key(
    high_key: bool, over: dict[str, Any], served: list[str]
) -> None:
    """Fails when `memory.history` lists a people tag on a version it serves without its
    text of a key with a `high` version, or drops a tag of a version it serves whole or
    of a key with none."""
    from server.memory.app.curation import history_row

    guard = HistoryGuard("decision:k", frozenset(), {}, frozenset())
    if high_key:
        guard = HistoryGuard("decision:k", frozenset(), {}, frozenset(), high=frozenset({KEY}))
    assert history_row(_version(**over), guard, set()).tags == served


def test_a_refused_history_row_serves_no_people_tag_of_a_high_key() -> None:
    """Fails when a version whose text a deletion refuses lists a people tag of a key
    with a `high` version."""
    from server.memory.app.curation import history_row

    guard = HistoryGuard(
        "decision:k", frozenset(), {}, frozenset({("m", 7)}), high=frozenset({KEY})
    )
    row = history_row(_version(), guard, set())
    assert (row.value, row.tags) == (None, OTHERS)
