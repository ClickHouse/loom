"""The capture review fields of memory.set_from_messages: `proposed` holds one session's
facts for their writer's review, and `expire_offered_before` may come alone."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_bulk import (
    REFUSED,
    REJECTED_BEFORE,
    MemorySetFromMessagesInput,
    _BulkSetResult,
    refused_facts,
)

_OFFERED = datetime(2026, 1, 5, tzinfo=UTC)


def _capture(**fields: Any) -> MemorySetFromMessagesInput:
    body: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "messages": [{"role": "user", "content": "Deploys run on Tuesdays."}],
    }
    return MemorySetFromMessagesInput(**body, **fields)


def test_proposed_needs_session() -> None:
    """Fails when a capture with no session can be held: rule (c) and the `mine` listing
    reach a session memory only, so such a row would wait with no one to decide it."""
    with pytest.raises(ValidationError, match="send session_id"):
        _capture(proposed=True)
    assert _capture(proposed=True, session_id="s1").proposed


def test_expire_alone_accepted() -> None:
    """Fails when the expiry instant needs `proposed`: a client that turned review off
    while memories still wait sends it alone, and its capture is served."""
    capture = _capture(expire_offered_before=_OFFERED)
    assert (capture.proposed, capture.expire_offered_before) == (False, _OFFERED)


@pytest.mark.parametrize(
    "fields",
    [{"proposed": True, "session_id": "s1"}, {"expire_offered_before": _OFFERED}],
    ids=["proposed", "expire_offered_before"],
)
def test_neither_field_with_a_typed_record(fields: dict[str, Any]) -> None:
    """Fails when a typed record, which writes one row outside the extraction pipeline,
    takes a field it would silently ignore."""
    with pytest.raises(ValidationError, match="do not apply to record_schema"):
        _capture(record_schema={"city": "string"}, memory_key="home", **fields)


def test_a_text_dropped_before_is_a_refusal() -> None:
    """Fails when an entry refused as `rejected_before` is reported as written, so its
    evidence and chunks would attach to a row that does not exist."""
    assert REJECTED_BEFORE in REFUSED
    result = _BulkSetResult(memory_key="k", version=0, conflict_verdict=REJECTED_BEFORE)
    assert [f.verdict for f in refused_facts([result])] == [REJECTED_BEFORE]
