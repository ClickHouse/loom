"""`knowledge.source.list` judges each entry's health, bound and success age by the rule the
org-wide list uses, from the states it already read, and shows a stored probe only as
`source_probe_state.record_of` reads it; a caller not shown a source's details sees neither
its probe nor its failed items. CH-free: the store is `test_knowledge_sources`' fake."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_sources import (
    FailedCountsOut,
    KnowledgeSourceListInput,
    KnowledgeSourceSync,
    ProbeOut,
)
from server.knowledge.app import connected_accounts
from server.knowledge.app import sources as app
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.test_knowledge_sources import NS, ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CREATED = NOW - timedelta(days=3)


def _at(**ago: float) -> str:
    return (NOW - timedelta(**ago)).isoformat()


def _source(fake: _Store, name: str, detail: dict[str, Any] | None, **fields: Any) -> None:
    fake.rows[(ORG, NS, name)] = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name=name,
        kind="gdrive",
        source_id=f"id-{name}",
        created_at=CREATED,
        **fields,
    )
    if detail is not None:
        fake.states[name] = {"state_value": "", "detail": json.dumps(detail)}


def _list(monkeypatch: pytest.MonkeyPatch) -> dict[str, KnowledgeSourceSync]:
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    out = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    return {entry.name: entry.sync for entry in out.sources}


def test_every_entry_carries_its_health_bound_and_success_age(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry's age runs from its last turn rather than its last ok one, when
    a source that never succeeded reads 0 rather than its age since registration, or when
    the bound is not the one the org-wide list shows."""
    _source(fake, "current", {"status": "ok", "last_synced_at": _at(minutes=10)})
    failing = {"status": "failed", "last_synced_at": _at(minutes=5), "last_ok_at": _at(hours=2)}
    _source(fake, "failing", failing)
    _source(fake, "never", {"status": "failed", "last_synced_at": _at(minutes=1)})
    _source(fake, "new", None)
    syncs = _list(monkeypatch)
    bound = content_bound_s(
        int(settings.knowledge_source_sync_interval_seconds),
        settings.knowledge_source_age_objective_factor,
    )
    judged = {name: (s.health, s.lag_bound_s, s.last_success_age_s) for name, s in syncs.items()}
    assert judged == {
        "current": ("current", bound, 600),
        "failing": ("not_syncing", bound, 7200),
        "never": ("not_syncing", bound, 3 * 86_400),
        "new": ("unknown", None, 3 * 86_400),
    }


def test_a_source_whose_sync_block_is_cut_is_not_judged(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored source's entry, whose sync block the namespace's readers see
    only as its status and last sync, carries a judgement drawn from what they are not
    shown."""
    detail = {"status": "failed", "last_synced_at": _at(minutes=5), "last_ok_at": _at(hours=2)}
    _source(fake, "mirror", detail, access="mirrored")
    sync = _list(monkeypatch)["mirror"]
    assert (sync.health, sync.lag_bound_s, sync.last_success_age_s) == (None, None, None)
    assert sync.status == "failed"


AT = "2026-06-01T11:00:00+00:00"


def _probe(fake: _Store, monkeypatch: pytest.MonkeyPatch, record: Any) -> ProbeOut | None:
    """The probe the list shows for a failing source whose sync state holds `record`."""
    _source(fake, "docs", {"status": "failed", "last_synced_at": _at(minutes=5), "probe": record})
    return _list(monkeypatch)["docs"].probe


@pytest.mark.parametrize(
    "record",
    [
        {"status": "exploded", "at": AT, "failures": 1},
        {"status": "failed", "at": "yesterday", "failures": 1},
        {"status": "failed", "at": "2026-06-01T11:00:00", "failures": 1},
        {"status": "failed", "at": AT, "failures": True},
        {"status": "failed", "at": AT, "failures": -1},
        {"status": "failed", "at": AT, "failures": "3"},
        "failed",
    ],
)
def test_a_probe_record_this_build_cannot_read_shows_none(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, record: Any
) -> None:
    """Fails when a malformed record fails the answer or reaches the wire."""
    assert _probe(fake, monkeypatch, record) is None


@pytest.mark.parametrize(
    ("reason", "shown"),
    [("credential_refused", "credential_refused"), ("later_code", ""), ("r" * 40, "")],
)
def test_a_probe_shows_its_status_count_and_known_reason(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, reason: str, shown: str
) -> None:
    """Fails when a recorded reason is dropped, or one this build does not know, of any
    length, reaches the wire."""
    record = {"status": "failed", "at": AT, "failures": 3, "reason": reason}
    probe = _probe(fake, monkeypatch, record)
    assert probe == ProbeOut(status="failed", at=AT, failures=3, reason=shown)


def test_a_caller_not_shown_the_details_sees_no_probe_or_failed_items(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the probe or the failed items of a connected source the caller does not
    own reach its entry, while a shared source's entry shows both."""
    detail = {
        "status": "failed",
        "last_synced_at": _at(minutes=5),
        "probe": {"status": "ok", "at": AT, "failures": 0},
        # Two items given up for their own failure, one for a dependency's.
        "file_waits": {
            "a": ["r", 3, "too_large"],
            "b": ["r", 3, "too_large"],
            "c": ["r", 3, "unreachable"],
        },
    }
    _source(fake, "shared", detail)
    _source(fake, "connected", detail, credential_mode="connected", owner_subject="owner-subject")
    monkeypatch.setattr(app.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(
        connected_accounts, "own_subject", AsyncMock(return_value=(ORG, "caller-subject"))
    )
    syncs = _list(monkeypatch)
    assert syncs["shared"].probe == ProbeOut(status="ok", at=AT)
    assert syncs["shared"].failed_counts == FailedCountsOut(item=2, dependency=1)
    assert (syncs["connected"].probe, syncs["connected"].failed_counts) == (None, None)
