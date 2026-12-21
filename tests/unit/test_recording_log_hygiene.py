"""The logs of a recording source read by scope hold ids and counts: no topic, transcript
line, person's name or email, and no page token, through a full turn, a page token the
store refuses and a rate limit."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.app import source_sync
from tests.fixtures.recording_store import VTT, RecordingStore
from tests.unit.test_knowledge_source_sync import _World, world  # noqa: F401
from tests.unit.test_recording_discovery import (  # noqa: F401
    NAME,
    ORDER,
    USERS,
    _days_ago,
    _detail,
    _scoped,
    store,
)
from tests.unit.upstream_budget_fake import FakeBudgets

TOPICS = ["Quarterly roadmap review", "Hiring panel debrief", "Vendor contract talks"]


def _secrets(meetings: RecordingStore) -> list[str]:
    """Every text of the store's that no log may hold, case-folded."""
    lines = [line.split(": ", 1)[-1] for line in VTT.splitlines() if ": " in line]
    names = [line.split(": ", 1)[0] for line in VTT.splitlines() if ": " in line]
    return [t.casefold() for t in (*TOPICS, *lines, *names, *USERS, *meetings.tokens) if t]


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        f"{r.getMessage()} {json.dumps(r.args, default=str)} {r.exc_text or ''}"
        for r in caplog.records
    ).casefold()


@pytest.fixture
def quiet_http_client() -> Iterator[None]:
    """The HTTP client's request lines name every URL; the server quiets them as
    `configure_logging` does. Not `caplog.set_level`, which would raise its handler's level
    too and hide every record under WARNING."""
    log = logging.getLogger("httpx")
    before = log.level
    log.setLevel(logging.WARNING)
    yield
    log.setLevel(before)


@pytest.mark.usefixtures("quiet_http_client")
def test_no_log_of_a_scoped_turn_holds_meeting_text_a_person_or_a_page_token(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    upstream_budgets: FakeBudgets,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store.page_size = 1
    world.sources = [_scoped()]
    for n, email in enumerate(USERS):
        store.add_meeting(email, store.meeting(f"m-{n}-a", _days_ago(3), topic=TOPICS[n]))
        store.add_meeting(email, store.meeting(f"m-{n}-b", _days_ago(4), topic=TOPICS[n]))
    # A refused page token in the first window, then a rate limit in the second.
    store.expire[ORDER[1]] = 1
    second_window = (datetime.now(UTC).date() - timedelta(days=59)).isoformat()
    store.rate_limited.add((ORDER[2], second_window))
    asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    assert (detail["status"], detail["page_token_expired"]) == ("rate_limited", 1)
    store.rate_limited.clear()
    upstream_budgets.now += store.retry_after_s + 1
    asyncio.run(source_sync.run_sync())
    assert _detail(world, NAME)["status"] == "ok"
    assert len(world.upserts) == 6 and store.tokens
    logged = _logged(caplog)
    # The turn's own debug lines were read, one for each user of each window listed.
    assert sum("recording discovery" in r.getMessage() for r in caplog.records) >= 9
    assert [s for s in _secrets(store) if s in logged] == []
    held = json.dumps(world.states).casefold()
    assert [s for s in (*USERS, *store.tokens) if s.casefold() in held] == []
