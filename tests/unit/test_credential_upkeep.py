"""The hourly count of overdue credentials (`credential_upkeep`) and its gauge: it counts the
registry's listed entries only, each by the age `credentials.list` shows, reads no value,
counts nothing while `credential_max_age_days` is 0, and its reading stops once it is older
than two of the worker's intervals."""

from __future__ import annotations

import base64
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.sealed_columns import SealedColumn
from server.identity.store import credentials as store
from server.identity.workers import credential_upkeep as upkeep
from server.observability import credential_age
from server.settings import settings

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _head(at: datetime) -> str:
    """The first 12 characters of a token made at `at`."""
    raw = b"\x80" + int(at.timestamp()).to_bytes(8, "big") + b"\x00" * 3
    return base64.urlsafe_b64encode(raw).decode()[:12]


SEALED = SealedColumn(
    "loom.t",
    "c",
    "p",
    ("org", "name"),
    kind="repository",
    owner_scope="namespace",
    namespace="namespace",
)
CONNECTED = SealedColumn(
    "loom.a", "c", "p", ("org", "subject"), kind="connected_account", age_from="connected_at"
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pages: dict[str, list[dict[str, Any]]] = {
        "loom.t": [
            {"key": ("acme", "a"), "head": _head(NOW - timedelta(days=40)), "age_from": None},
            {"key": ("acme", "b"), "head": _head(NOW - timedelta(days=3)), "age_from": None},
        ],
        "loom.a": [
            # Refreshed today, which reseals it; connected 40 days back.
            {"key": ("acme", "ana"), "head": _head(NOW), "age_from": NOW - timedelta(days=40)},
            # A zero connection time is no age, as the list reads it: never overdue.
            {"key": ("acme", "bo"), "head": _head(NOW), "age_from": datetime(1970, 1, 1)},
        ],
    }
    calls: list[dict[str, Any]] = []
    sources = [store.Source(SEALED, False), store.Source(CONNECTED, False)]

    async def entry_page(source: store.Source, **kw: Any) -> list[dict[str, Any]]:
        calls.append({"table": source.entry.table, **kw})
        return pages[source.entry.table]

    async def live_consents(org: str | None) -> list[dict[str, Any]]:
        assert org is None
        return [
            {"granted_at": NOW - timedelta(days=31)},
            {"granted_at": NOW},
            {"granted_at": datetime(1970, 1, 1)},
        ]

    monkeypatch.setattr(upkeep.store, "sources", lambda: sources)
    monkeypatch.setattr(upkeep.store, "entry_page", entry_page)
    monkeypatch.setattr(upkeep.store, "live_consents", live_consents)
    monkeypatch.setattr(upkeep, "utc_now", lambda: NOW)
    monkeypatch.setattr(upkeep, "set_query_tag", lambda _tag: None)
    monkeypatch.setattr(upkeep, "record_pass", lambda _name: contextlib.nullcontext())
    credential_age.forget()
    yield {"calls": calls}
    credential_age.forget()


async def test_the_pass_counts_each_kind_by_the_age_the_list_shows(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    result = await upkeep.run_pass()
    assert credential_age.readings() == {"repository": 1, "connected_account": 1, "delegation": 1}
    assert (result.counted, result.overdue) == (7, 3)
    # Every org's rows, no value read, keyset by key.
    assert {(c["org"], c["values"], c["after"]) for c in world["calls"]} == {(None, False, None)}


async def test_no_limit_counts_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "credential_max_age_days", 0)
    result = await upkeep.run_pass()
    assert credential_age.readings() == {"repository": 0, "connected_account": 0, "delegation": 0}
    assert result.overdue == 0 and world["calls"] == []


def test_a_reading_older_than_two_intervals_stops_reporting() -> None:
    credential_age.set_overdue({"source": 2}, at=100.0)
    assert credential_age.readings(now=100.0 + credential_age.FRESH_FOR_S - 1) == {"source": 2}
    assert credential_age.readings(now=100.0 + credential_age.FRESH_FOR_S) == {}
    credential_age.forget()
    assert credential_age.readings() == {}


def test_a_reading_lasts_two_of_the_workers_registered_intervals() -> None:
    """Fails when the registry's interval and the gauge's drift apart: the gauge would go
    stale between passes and the alert's series would drop."""
    from server.workers import registry

    assert registry.worker_spec(upkeep.WORKER).interval_seconds == credential_age.INTERVAL_S
    assert credential_age.FRESH_FOR_S == 2 * credential_age.INTERVAL_S


def test_the_gauge_reports_by_kind_on_the_lease_holder_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.workers import leader

    credential_age.set_overdue({"source": 2, "repository": 0}, at=credential_age.time.monotonic())
    monkeypatch.setattr(leader, "current", lambda: None)
    points = credential_age.reading(None)
    assert sorted((p.value, p.attributes["kind"]) for p in points) == [
        (0, "repository"),
        (2, "source"),
    ]
    monkeypatch.setattr(leader, "current", lambda: SimpleNamespace(held=False))
    assert credential_age.reading(None) == []
    credential_age.forget()


def test_a_listed_entry_alone_is_counted() -> None:
    assert all(s.entry.listed for s in store.sources())
