"""The embedding route recheck worker (`embedding_route_recheck`): a stored route is
verified again on its interval, at once when the spaces its role serves change, and after
a failure a pass later, then twice as long per failure in a row; a pass keeps the
generation, a failure moves it and stores Loom's own words, and a route changed, held or
unopenable meanwhile is left alone."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.clients.embedding_route import RouteFailure
from server.core import org_registry
from server.embedding.fake import FakeNGramEmbedder
from server.identity.app import embedding_route_verify
from server.identity.workers import embedding_route_recheck as worker
from tests.unit.test_embedding_endpoint_ops import SPACE, URL, _set, _Table, _Verify
from tests.unit.test_embedding_endpoint_ops import org_admin as org_admin  # the fixtures
from tests.unit.test_embedding_endpoint_ops import table as table
from tests.unit.test_embedding_endpoint_ops import verify as verify


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(org_registry, "work_refused", none_refused)
    worker._checked.clear()


def _pass() -> int:
    return asyncio.run(worker.run_pass())


def _row(table: _Table) -> dict[str, Any]:
    return table.rows["acme", "served"]


def _age(seconds: float) -> None:
    """Every route's last check `seconds` older."""
    for key, (at, spaces, failures) in worker._checked.items():
        worker._checked[key] = (at - seconds, spaces, failures)


def test_a_route_that_passes_keeps_its_generation_and_is_not_checked_again_until_due(
    table: _Table, verify: _Verify, org_admin, settings_override
) -> None:
    """Fails when a pass that finds the route unchanged moves its generation, which drops
    the org's cached vectors, or checks it again before its interval."""
    settings_override(embedding_route_recheck_interval_s=3600)
    _set()
    before = dict(_row(table))
    verify.asked.clear()
    verify.full.clear()
    assert _pass() == 1
    assert _row(table) == before
    assert verify.asked == [(URL, SPACE), (URL, "space-b")]
    assert verify.full == []  # the save sent the full batch for both
    assert _pass() == 0
    settings_override(embedding_route_recheck_interval_s=0)
    assert _pass() == 1


def test_a_failure_moves_the_generation_and_a_pass_after_it_serves_again(
    table: _Table, verify: _Verify, org_admin, settings_override
) -> None:
    """Fails when a route that stopped answering keeps serving its spaces under the same
    generation, when the same failure rewrites the row each pass, when a failing route is
    checked at every pass on its org's key, or when a route back up waits for its
    interval."""
    settings_override(embedding_route_recheck_interval_s=3600)
    _set()
    verify.why[SPACE] = "the endpoint answered HTTP 500"
    assert _pass() == 1
    failed = dict(_row(table))
    assert failed["generation"] == 2 and failed["spaces"] == "[]"
    assert failed["last_error"] == "verification failed for fake-8: the endpoint answered HTTP 500"
    assert _pass() == 0  # not before a pass
    _age(60)
    verify.full.clear()
    assert _pass() == 1
    assert _row(table) == failed  # the same failure writes nothing
    assert verify.full == [SPACE]  # a space it lost takes the full batch again
    _age(60)
    assert _pass() == 0  # a second failure in a row waits twice as long
    _age(60)
    verify.why.clear()
    assert _pass() == 1
    back = _row(table)
    assert back["generation"] == 3 and back["last_error"] == ""
    assert {s["space"] for s in worker.embedding_route.spaces_of(back["spaces"])} == {
        SPACE,
        "space-b",
    }


def test_a_busy_check_leaves_the_route_as_it_is_and_counts_no_failure(
    table: _Table, verify: _Verify, org_admin, settings_override
) -> None:
    """Fails when a wait the endpoint asked for, or a call this process had no room to
    send, takes the route out of service, counts as a failure, or puts off its check."""
    settings_override(embedding_route_recheck_interval_s=3600)
    _set()
    before = dict(_row(table))
    verify.busy = RouteFailure("asked to wait (HTTP 429)", busy=True, retry_after_s=30.0)
    assert _pass() == 0
    assert _row(table) == before
    assert worker._checked == {}
    verify.busy = None
    assert _pass() == 1  # due at the next pass
    assert _row(table) == before
    assert worker._checked["acme", "served"][2] == 0


def test_a_route_down_for_any_number_of_checks_waits_at_most_the_interval(
    settings_override,
) -> None:
    """Fails when the doubling wait of a route that keeps failing overflows: the pass would
    stop at that route, and no route after it would be checked again."""
    settings_override(embedding_route_recheck_interval_s=3600)
    key, wanted = ("acme", "served"), frozenset({SPACE})
    worker._checked[key] = (0.0, wanted, 1025)
    assert not worker._due(key, wanted, 3599.0)
    assert worker._due(key, wanted, 3600.0)


def test_a_cleared_route_leaves_no_check_behind(table: _Table, verify: _Verify, org_admin) -> None:
    """Fails when the worker keeps the last check of a route that is no longer stored."""
    _set()
    assert _pass() == 1 and ("acme", "served") in worker._checked
    table.rows["acme", "served"] = {**_row(table), "base_url": ""}
    assert _pass() == 0
    assert worker._checked == {}


def test_a_pass_clears_a_calls_last_error_and_keeps_the_generation(
    table: _Table, verify: _Verify, org_admin
) -> None:
    _set()
    table.rows["acme", "served"] = {**_row(table), "last_error": "answered HTTP 502"}
    assert _pass() == 1
    assert (_row(table)["last_error"], _row(table)["generation"]) == ("", 1)


def test_a_change_of_the_spaces_a_role_serves_checks_the_route_at_once(
    monkeypatch: pytest.MonkeyPatch, table: _Table, verify: _Verify, org_admin, settings_override
) -> None:
    """Fails when a queued model change waits a whole interval for its routes' check, which
    the rebuild then waits on."""
    settings_override(embedding_route_recheck_interval_s=3600)
    _set()
    assert _pass() == 1
    embedder = FakeNGramEmbedder(dim=8, space=SPACE)

    async def changed(role: str) -> list[embedding_route_verify.Space]:
        return [
            embedding_route_verify.Space(SPACE, "fake-8", embedder, required=True),
            embedding_route_verify.Space("space-c", "target-8", embedder, required=False),
        ]

    monkeypatch.setattr(embedding_route_verify, "spaces_to_verify", changed)
    verify.full.clear()
    assert _pass() == 1
    assert verify.full == ["space-c"]  # new to the route
    row = _row(table)
    assert {s["space"] for s in worker.embedding_route.spaces_of(row["spaces"])} == {
        SPACE,
        "space-c",
    }
    assert row["generation"] == 2


def test_a_row_changed_during_the_check_is_left_to_the_next_pass(
    monkeypatch: pytest.MonkeyPatch, table: _Table, verify: _Verify, org_admin
) -> None:
    """Fails when a check overwrites a save or a clear that landed while it ran."""
    _set()
    verify.why[SPACE] = "the endpoint answered HTTP 500"
    real = verify.__call__

    async def saved_meanwhile(route: Any, embedder: Any, space: str, **kw: Any) -> str:
        table.rows["acme", "served"] = {**_row(table), "generation": 7}
        return await real(route, embedder, space, **kw)

    monkeypatch.setattr(embedding_route_verify, "verify", saved_meanwhile)
    assert _pass() == 1
    assert _row(table)["generation"] == 7 and _row(table)["last_error"] == ""


@pytest.mark.parametrize(
    "change",
    [{"held": 1}, {"base_url": ""}, {"key_enc": "not-sealed"}, {"role": "retired"}],
)
def test_a_held_cleared_unopenable_or_unknown_route_is_passed_over(
    table: _Table, verify: _Verify, org_admin, change: dict[str, Any]
) -> None:
    _set()
    table.rows["acme", "served"] = {**_row(table), **change}
    verify.asked.clear()
    assert _pass() == 0
    assert verify.asked == []


def test_an_org_the_cell_takes_no_work_from_and_an_unread_list_check_nothing(
    monkeypatch: pytest.MonkeyPatch, table: _Table, verify: _Verify, org_admin
) -> None:
    _set()
    answers: list[list[str] | None] = [["acme"], None]

    async def refused() -> list[str] | None:
        return answers.pop(0)

    monkeypatch.setattr(org_registry, "work_refused", refused)
    assert _pass() == 0 and _pass() == 0
    assert verify.asked == [(URL, SPACE), (URL, "space-b")]  # the save's own


def test_a_role_whose_spaces_cannot_be_built_holds_back_its_own_routes(
    monkeypatch: pytest.MonkeyPatch, table: _Table, verify: _Verify, org_admin
) -> None:
    _set()

    async def unbuilt(role: str) -> list[embedding_route_verify.Space]:
        raise RuntimeError("no content endpoint")

    monkeypatch.setattr(embedding_route_verify, "spaces_to_verify", unbuilt)
    assert _pass() == 0


def test_a_content_route_waits_quietly_while_no_content_endpoint_is_configured(
    monkeypatch: pytest.MonkeyPatch, table: _Table, verify: _Verify, org_admin, caplog
) -> None:
    """Fails when a content route left from an earlier configuration is verified against
    the served model's prefix, then marked failing and retried at every pass."""
    _set()
    table.rows["acme", "content"] = {**_row(table), "role": "content"}
    monkeypatch.setattr(embedding_route_verify, "content_endpoint", lambda: False)
    verify.asked.clear()
    assert _pass() == 1  # the served route alone
    assert verify.asked == [(URL, SPACE), (URL, "space-b")]
    assert table.rows["acme", "content"]["last_error"] == ""
    assert "could not be built" not in caplog.text
