"""`source.state_changed` as a namespace webhook event: its id, its body of ids and states
alone, the memory events a registration takes by default, the fleet gate a registration
naming it waits for, and the source id `knowledge.source.list` answers for a receiver to
match it with."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError
from server.knowledge.api.models_sources import KnowledgeSourceListInput
from server.knowledge.app import source_state_notices
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.source_state_notices import Notice
from server.memory.api.models_webhook import WebhookRegisterInput
from server.memory.app import webhooks as app
from server.memory.domain.webhook_events import (
    MEMORY_EVENT_TYPES,
    SOURCE_NOTICE_MIGRATION,
    event_body,
    source_change,
)
from server.memory.store import pg_webhook_jobs
from server.memory.store import webhooks as store
from tests.unit.principals import acting_as, principal
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

NOW = datetime(2026, 12, 1, 12, 0)
REF = "LOOM_WEBHOOK_SECRET_ACME__CHAT"
AT = "2026-12-01T11:59:59.250Z"
SOURCE_BODY_KEYS = [
    "type",
    "event_id",
    "org",
    "namespace",
    "source_id",
    "state",
    "previous_state",
    "actor",
    "request_id",
    "occurred_at",
]
MEMORY_BODY_KEYS = [
    "type",
    "event_id",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_id",
    "version",
    "actor",
    "request_id",
    "erasure_id",
    "occurred_at",
]


def _change(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "chat",
        "source_id": "src-1",
        "previous": "ok",
        "state": "failed",
        "at": AT,
    }
    return source_change(**{**fields, **over})


def _row(change: dict[str, Any], event: str = "source.state_changed") -> dict[str, Any]:
    return app._outbox_row(event, "wh1", change, actor="worker:sync", request_id="", now=NOW)


def test_a_source_events_id_is_its_webhook_source_states_and_time() -> None:
    same = app.event_id("wh1", "source.state_changed", _change())
    assert same == app.event_id("wh1", "source.state_changed", _change())
    others = [
        app.event_id("wh2", "source.state_changed", _change()),
        app.event_id("wh1", "source.state_changed", _change(source_id="src-2")),
        app.event_id("wh1", "source.state_changed", _change(previous="needs_reconnect")),
        app.event_id("wh1", "source.state_changed", _change(state="ok", previous="failed")),
        app.event_id("wh1", "source.state_changed", _change(at="2026-12-01T12:05:00.000Z")),
    ]
    assert len({same, *others}) == 6


def test_a_memory_events_id_is_unchanged() -> None:
    """Receivers drop repeats by id: the memory seeds stay byte for byte."""
    memory = {"memory_id": "11111111-1111-1111-1111-111111111111", "version": 7}
    assert app.event_id("wh1", "memory.written", memory) == "2bdedbef42a9d6a99c12f769d0eb536e"
    erased = {"erasure_id": "er-1"}
    assert app.event_id("wh1", "memory.erased", erased) == "781607b457571fa706f413938b882551"


def test_a_source_body_holds_ids_and_states_alone() -> None:
    row = _row(_change())
    body = json.loads(event_body(row))
    assert list(body) == SOURCE_BODY_KEYS
    assert (body["source_id"], body["previous_state"], body["state"]) == ("src-1", "ok", "failed")
    assert body["occurred_at"] == "2026-12-01T12:00:00.000Z"
    # The outbox row names no memory: the identity tuple at its defaults.
    assert (row["memory_key"], row["memory_id"], row["memory_version"]) == ("", "", 0)
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert set(row) == set(store.OUTBOX_COLS)


def test_a_memory_body_and_row_keep_their_shape() -> None:
    change = {
        "org": "acme",
        "namespace": "chat",
        "agent": "bot",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": "user/pref/tea",
        "memory_id": "m1",
        "version": 3,
    }
    row = _row(change, "memory.written")
    assert list(json.loads(event_body(row))) == MEMORY_BODY_KEYS
    assert (row["source_id"], row["source_state"], row["previous_state"]) == ("", "", "")


def test_a_source_event_rides_its_job_and_reads_back_whole() -> None:
    """Under the Postgres authority the source id and both states are job payload keys,
    and a memory event's payload gains none."""
    job = pg_webhook_jobs.new_job({**_row(_change()), "event_id": "0" * 32})
    assert {k: job.payload[k] for k in pg_webhook_jobs.SOURCE_KEYS} == {
        "source_id": "src-1",
        "source_state": "failed",
        "previous_state": "ok",
    }
    event = pg_webhook_jobs._event(job.payload, job.user_id, job.namespace, NOW)
    assert (event["source_id"], event["source_state"], event["actor"]) == (
        "src-1",
        "failed",
        "worker:sync",
    )
    memory = {**_row(_change(), "memory.written"), "event_id": "1" * 32}
    assert set(pg_webhook_jobs.SOURCE_KEYS).isdisjoint(pg_webhook_jobs.new_job(memory).payload)


def test_a_registration_takes_every_memory_event_by_default() -> None:
    body = WebhookRegisterInput(org="acme", namespace="chat", url="https://x", secret_ref=REF)
    assert body.events == list(MEMORY_EVENT_TYPES)
    assert "source.state_changed" not in body.events and len(body.events) == 6


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The registry's writes and the fleet gate's reads, in memory."""
    seen: dict[str, list[Any]] = {"rows": [], "fleet": []}
    ready = [False]

    async def listed(org: str, namespace: str) -> list[dict[str, Any]]:
        return list(seen["rows"])

    async def insert(row: dict[str, Any]) -> None:
        seen["rows"].append(row)

    async def no_refusal(url: str) -> tuple[str, str]:
        return "", ""

    async def fleet_at(ch: Any, migration: int) -> bool:
        seen["fleet"].append(migration)
        return ready[0]

    monkeypatch.setattr(store, "namespace_webhooks", listed)
    monkeypatch.setattr(store, "insert_webhook", insert)
    monkeypatch.setattr(app, "url_refusal", no_refusal)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    seen["ready"] = ready
    return seen


def _register(*events: str) -> Any:
    body = WebhookRegisterInput(
        org="acme", namespace="chat", url="https://chat.example/h", secret_ref=REF, events=events
    )
    return asyncio.run(app.handle_webhook_register(body))


def test_a_registration_naming_the_source_event_waits_for_the_fleet(
    registered: dict[str, list[Any]],
) -> None:
    with pytest.raises(OverloadedError) as refused:
        _register("memory.written", "source.state_changed")
    assert str(refused.value) == machines.ROLLOUT_INCOMPLETE
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert registered["rows"] == [] and registered["fleet"] == [SOURCE_NOTICE_MIGRATION]
    registered["ready"][0] = True
    out = _register("source.state_changed")
    assert out.webhook.events == ["source.state_changed"]
    assert [r["events"] for r in registered["rows"]] == [["source.state_changed"]]


def test_a_memory_only_registration_never_reads_the_fleet(
    registered: dict[str, list[Any]],
) -> None:
    out = _register(*MEMORY_EVENT_TYPES)
    assert out.webhook.events == sorted(MEMORY_EVENT_TYPES)
    assert registered["fleet"] == []


def test_a_viewers_list_entry_names_the_source_its_notice_names(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    announced: list[Any] = []

    async def announce(changes: Any, **_: Any) -> bool:
        announced.extend(changes)
        return True

    monkeypatch.setattr(source_state_notices.webhooks, "announce", announce)
    asyncio.run(source_ops.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    asyncio.run(source_state_notices.send([(src, Notice("ok", "failed", AT))]))
    with acting_as(principal("viewer", namespaces=(NS,))):
        listed = asyncio.run(
            source_ops.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        )
    [entry] = listed.sources
    [(event, change)] = announced
    assert event == "source.state_changed"
    assert entry.source_id == change["source_id"] == src.source_id != ""
