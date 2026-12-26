"""The deployment the journey tests talk to (`tests/unit/journey_answers.py`): which answer
a request takes, what it records of each, and when it fails the journey."""

from __future__ import annotations

from typing import Any

import httpx
import pydantic
import pytest
from fastapi.routing import APIRoute

from server.operations.route_contracts import ROUTE_CONTRACTS
from tests.unit.journey_answers import ROUTE_MODELS, Answer, Journey, served, token, whoami
from tests.unit.served_routes import every_route


def _post(
    journey: Journey, op: str, body: Any, *, host: str = "a.example", auth: str = ""
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {auth}"} if auth else {}
    with httpx.Client(transport=journey.transport) as client:
        return client.post(f"https://{host}/v1/{op}", json=body, headers=headers)


def _disabled(name: str) -> Answer:
    return served("admin/bots.disable", {"disabled": name})


def test_a_request_takes_the_next_answer_queued_for_its_op(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a request is answered out of its op's queue order or from another op's
    queue, or when `done()` fails a journey whose every request took an answer."""
    journey = Journey(capsys)
    journey.queue(_disabled("first"), whoami("ana@example.com"), _disabled("second"))
    disable = "admin/bots.disable"
    assert _post(journey, disable, {"name": "first"}).json() == {"disabled": "first"}
    assert _post(journey, "whoami", None).json()["subject"] == "ana@example.com"
    assert _post(journey, disable, {"name": "second"}).json() == {"disabled": "second"}
    journey.done()


def test_done_fails_on_a_request_no_answer_was_queued_for(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a request with no answer queued for its op is answered as if served, or
    goes unrecorded so that `done()` passes."""
    journey = Journey(capsys)
    answer = _post(journey, "memory.get", {"key": "k"})
    assert (answer.status_code, answer.json()["detail"]["code"]) == (501, "UNANSWERED")
    assert journey.unanswered == ["memory.get"]
    with pytest.raises(AssertionError):
        journey.done()


def test_done_fails_on_an_answer_left_unasked(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when `done()` passes while an answer the journey queued was never asked
    for: a step the journey meant to drive did not send its request."""
    journey = Journey(capsys)
    journey.queue(_disabled("first"), _disabled("second"))
    _post(journey, "admin/bots.disable", {"name": "first"})
    with pytest.raises(AssertionError):
        journey.done()


@pytest.mark.parametrize(
    ("op", "body"),
    [
        # A registered op: its output model.
        ("erasure.request", {"erasure_id": "er-1", "status": "in_progress", "steps": "none"}),
        # A route outside the registry: the model it answers with.
        ("admin/settings.set", {"setting": None}),
        ("whoami", {"subject": "ana@example.com"}),
    ],
)
def test_served_refuses_a_body_the_ops_model_refuses(op: str, body: dict[str, Any]) -> None:
    """Fails when an answer the op could never serve is queued: a shape change in the op
    would leave the journeys that read it passing."""
    with pytest.raises(pydantic.ValidationError):
        served(op, body)


def test_bodies_are_each_request_of_the_op_in_order_to_the_host_given(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `bodies` leaves out a request of the op, holds another op's, changes
    their order, or holds another host's request when a host is given."""
    journey = Journey(capsys)
    journey.queue(_disabled("a"), _disabled("b"), _disabled("c"), whoami("ana@example.com"))
    for name, host in (("a", "old.example"), ("b", "new.example"), ("c", "old.example")):
        _post(journey, "admin/bots.disable", {"name": name}, host=host)
    _post(journey, "whoami", None, host="old.example")
    every = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
    assert journey.bodies("admin/bots.disable") == every
    assert journey.bodies("admin/bots.disable", "old.example") == [every[0], every[2]]
    assert journey.bodies("admin/bots.disable", "other.example") == []


def test_each_request_records_the_caller_its_token_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a request's caller is not the subject of the token `token` built, or
    when a token of another shape is read as naming one."""
    journey = Journey(capsys)
    for auth in (token("pat@example.com"), "worker-token", ""):
        _post(journey, "memory.get", {}, auth=auth)
    assert [s.caller for s in journey.sent] == ["pat@example.com", "", ""]


def test_each_route_model_is_the_one_its_route_answers_with() -> None:
    """Fails when `ROUTE_MODELS` checks a route's answer with another model than its
    pinned contract's, or than the one the route declares: a journey would answer what
    the route never serves."""
    pinned = {c.key: c.response for c in ROUTE_CONTRACTS if c.response is not None}
    declared = {r.path: r.response_model for r in every_route() if isinstance(r, APIRoute)}
    for op, model in ROUTE_MODELS.items():
        path = f"/v1/{op}"
        assert model == pinned.get(path, declared[path]), op
