# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""Checking a stored live source again (`sources.recheck`, `live.source.check`): the golden
item stays as approval left it, a failed run keeps the passing check's time and the stored
objects and tells the owners on every run, a run cut at its bound writes only when it ran,
and a registration changed under the check, or removed before it, is left as it is."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import NotFoundError, ValidationError
from server.live.api.models_sources import LiveSourceCheckInput
from server.live.app import sources as handlers
from server.live.domain.model import SourceRow
from tests.unit.test_live_sources import _GOLDEN, _T, Store, store  # noqa: F401 — fixture reuse

_STORED_OBJECTS = '[{"object": "db.events", "columns": []}]'


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def notify_owner(row: SourceRow, *, kind: str, subject: Any) -> None:
        sent.append({"source_id": row.source_id, "kind": kind, **subject})

    monkeypatch.setattr(handlers.notices, "notify_owner", notify_owner)
    return sent


@pytest.fixture
def failures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    counted: list[str] = []
    monkeypatch.setattr(
        handlers.metrics, "record_live_check_failure", lambda *, reason: counted.append(reason)
    )
    return counted


def _ready(store: Store, **changes: Any) -> dict[str, Any]:
    return store.seed(
        active_spec="d1",
        check_items=_GOLDEN,
        check_state="ready",
        objects_json=_STORED_OBJECTS,
        **changes,
    )


def _codes(row: dict[str, Any]) -> list[str]:
    return [c["code"] for c in json.loads(row["check_items"])]


async def test_a_passing_recheck_keeps_the_golden_item_and_stays_ready(
    store: Store, notices: list[dict[str, Any]]
) -> None:
    _ready(store)
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "ready"
    assert _codes(row)[-1] == "golden" and len(_codes(row)) == 11
    assert row["check_ok_at"] == row["checked_at"] > _T
    assert json.loads(row["objects_json"])[0]["object"] == "db.events"
    assert row["actor"] == "system:live" and not notices


async def test_a_failing_recheck_refuses_notifies_and_keeps_the_last_pass(
    store: Store, notices: list[dict[str, Any]], failures: list[str]
) -> None:
    _ready(store)
    store.target.grants.append("GRANT INSERT ON db.events TO reader")
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "refused"
    assert row["check_ok_at"] == _T and row["checked_at"] > _T
    assert row["objects_json"] == _STORED_OBJECTS
    assert "golden" in _codes(row)
    assert notices == [{"source_id": "src-1", "kind": "refused", "items": ["grants"]}]
    assert failures == ["grants"]
    # Still refused: told again, so a notice an earlier run lost still goes out; the
    # inbox keeps one a day.
    await handlers.recheck("acme", "team", "events", notify=True)
    assert len(notices) == 2


async def test_an_unopened_credential_refuses_without_a_connection(
    store: Store, notices: list[dict[str, Any]]
) -> None:
    _ready(store, credential_enc="not-a-sealed-value", server_version="24.3")
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "refused"
    login = next(c for c in json.loads(row["check_items"]) if c["code"] == "login")
    assert login["ok"] is False and login["sentence"] == "The stored credential cannot be opened."
    assert row["objects_json"] == _STORED_OBJECTS and row["server_version"] == "24.3"
    assert store.connects == [] and [n["kind"] for n in notices] == ["refused"]


async def test_a_registration_changed_under_the_check_is_left_as_it_is(store: Store) -> None:
    _ready(store)
    written = len(store.rows)
    store.race = lambda: store.seed(credential_enc="rotated", generation=4)
    assert await handlers.recheck("acme", "team", "events", notify=True) is None
    assert len(store.rows) == written + 1  # the rotate alone


async def test_check_answers_the_verdict_without_a_notice(
    store: Store, notices: list[dict[str, Any]]
) -> None:
    _ready(store)
    store.target.readonly = "0"
    out = await handlers.handle_check(
        LiveSourceCheckInput(org="acme", namespace="team", name="events")
    )
    assert out.check_state == "refused" and out.serving == "refused"
    failing = [c.code for c in out.checks or [] if not c.ok]
    assert failing == ["readonly"] and not notices


async def test_check_of_a_missing_source_is_not_found(store: Store) -> None:
    with pytest.raises(NotFoundError):
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="absent")
        )


async def test_a_recheck_of_a_removed_source_writes_nothing(store: Store) -> None:
    _ready(store)
    store.seed(deleted=1, credential_enc="")
    written = len(store.rows)
    assert await handlers.recheck("acme", "team", "events", notify=True) is None
    assert len(store.rows) == written and store.connects == []


async def test_a_check_cut_at_its_bound_writes_only_when_it_ran(
    store: Store, monkeypatch: pytest.MonkeyPatch, failures: list[str]
) -> None:
    before = _ready(store)
    monkeypatch.setattr(handlers, "CHECKLIST_S", 0.05)
    store.target.object_delay_s = 1.0
    with pytest.raises(ValidationError) as e:
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="events")
        )
    assert e.value.extra["reason"] == "check_timeout"
    # check_ok_at (2026-01-02 03:04:05) plus the default maximum age of two hours
    assert e.value.message == (
        "The checklist did not finish within 0 seconds; the last passing check stands "
        "until 2026-01-02 05:04 UTC."
    )
    after = store.rows[-1]
    changed = {k for k in after if after[k] != before[k]}
    assert changed == {"version", "checked_at", "updated_at", "actor"}
    assert failures == ["timeout"]


async def test_the_objects_are_read_at_most_max_in_flight_at_once(store: Store) -> None:
    objects = [f"db.t{n}" for n in range(20)]
    _ready(store, objects=objects, limits_json='{"max_in_flight": 4}')
    store.target.object_delay_s = 0.01
    store.target.object_codes = {"db.t7": 60}
    row = await handlers.recheck("acme", "team", "events", notify=False)
    assert store.target.most_in_flight == 4
    [item] = [c for c in json.loads(row["check_items"]) if c["code"] == "objects"] if row else []
    assert item["ok"] is False and item["subject"] == "db.t7"
    assert item["sentence"] == "An allowed object cannot be read: db.t7 (not found)."


async def test_a_cut_check_of_a_source_that_never_passed_says_so(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(store, check_ok_at=datetime(1970, 1, 1))
    monkeypatch.setattr(handlers, "CHECKLIST_S", 0.05)
    store.target.object_delay_s = 1.0
    with pytest.raises(ValidationError) as e:
        await handlers.recheck("acme", "team", "events", notify=True)
    assert e.value.message.endswith("; this live source has no passing check.")
