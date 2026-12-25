"""Each write of a source's status sends its state notice once that write landed: a turn's
end, a worker's commit and an edit of the sync detail (a check's release, a probe's
record). A source not shared with its namespace sends none."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.knowledge.app import source_notices, source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain.source_notices import NOTIFIED
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.knowledge.domain.sync_health import FAILING
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_worker_ops import _claim, _done, _World
from tests.unit.test_source_worker_ops import world as world  # the fixture

NAME = "design-decks"


class _Announced(list[tuple[str, dict[str, Any]]]):
    """The (event, change) pairs announced, each change with `stored`: the notice record
    the source's stored state held when it was announced, read by `read_stored`."""

    def __init__(self) -> None:
        super().__init__()
        self.read_stored: Any = lambda: None


@pytest.fixture
def announced(monkeypatch: pytest.MonkeyPatch) -> _Announced:
    sent = _Announced()

    async def announce(changes: Any, **_: Any) -> bool:
        sent.extend((event, {**change, "stored": sent.read_stored()}) for event, change in changes)
        return True

    monkeypatch.setattr(source_notices.webhooks, "announce", announce)
    return sent


def _stored_notice(fake: _Store) -> Any:
    return json.loads(fake.states[NAME]["detail"]).get(NOTIFIED)


def _states(announced: _Announced) -> list[tuple[str, str]]:
    return [(c["previous_state"], c["source_state"]) for _, c in announced]


def _turn(status: str) -> source_sync.TurnResult:
    turn = source_sync.TurnResult()
    turn.status = status
    return turn


def _added(fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced) -> Any:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(source_sync, "store", fake)
    announced.read_stored = lambda: _stored_notice(fake)
    return fake.rows[(ORG, NS, NAME)]


def test_a_turn_that_fails_an_ok_source_sends_one_notice_after_its_write(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)
    asyncio.run(source_sync._write_state(src, {}, _turn("ok")))
    assert announced == []
    for _ in range(2):
        asyncio.run(source_sync._write_state(src, fake.states[NAME], _turn("failed")))
    [(event, change)] = announced
    assert event == "source.state_changed"
    assert (change["org"], change["namespace"], change["source_id"]) == (ORG, NS, src.source_id)
    # Announced once the state holding its record was written.
    assert change["stored"]["state"] == "failed" and change["stored"]["at"] == change["at"]
    asyncio.run(source_sync._write_state(src, fake.states[NAME], _turn("ok")))
    assert _states(announced) == [("ok", "failed"), ("failed", "ok")]


def test_a_mirrored_sources_turn_sends_none(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)
    mirrored = dataclasses.replace(src, access=MIRRORED_ACCESS)
    fake.rows[(ORG, NS, NAME)] = mirrored
    asyncio.run(source_sync._write_state(mirrored, {}, _turn("failed")))
    assert announced == []


@pytest.mark.parametrize(
    ("credential_mode", "access"), [("shared", MIRRORED_ACCESS), ("connected", MIRRORED_ACCESS)]
)
def test_a_source_not_shared_with_its_namespace_is_never_stamped(
    fake: _Store,
    monkeypatch: pytest.MonkeyPatch,
    announced: _Announced,
    credential_mode: str,
    access: str,
) -> None:
    src = _added(fake, monkeypatch, announced)
    private = dataclasses.replace(src, credential_mode=credential_mode, access=access)
    detail = {"status": "failed"}
    assert source_notices.stamp(private, detail) is None and NOTIFIED not in detail
    shared = dataclasses.replace(src, access=NAMESPACE_ACCESS)
    assert source_notices.stamp(shared, detail) is not None


def test_a_commit_to_needs_reconnect_sends_one_notice(
    world: _World, announced: _Announced, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = world.assign()
    assert src.access == NAMESPACE_ACCESS
    announced.read_stored = lambda: world.detail().get(NOTIFIED)
    _done(_claim().claim, listing="partial", error="reconnect_required")
    [(_, change)] = announced
    assert (change["previous_state"], change["source_state"]) == ("ok", "needs_reconnect")
    assert change["source_id"] == src.source_id
    assert change["stored"]["state"] == "needs_reconnect"


@pytest.mark.parametrize("status", sorted(FAILING))
def test_an_edit_that_clears_a_failing_status_sends_one_notice(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced, status: str
) -> None:
    """A probe's or a check's release clears the status through the one edit path."""
    src = _added(fake, monkeypatch, announced)

    def set_to(value: str) -> Any:
        def edit(detail: dict[str, Any]) -> bool:
            detail["status"] = value
            return True

        return edit

    assert asyncio.run(app.edit_sync_detail(src, set_to(status)))
    assert asyncio.run(app.edit_sync_detail(src, set_to("")))
    assert _states(announced) == [("ok", status), (status, "ok")]
    assert announced[-1][1]["stored"]["state"] == "ok"


def test_an_edit_that_declines_sends_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)
    assert not asyncio.run(app.edit_sync_detail(src, lambda detail: False))
    assert announced == []
