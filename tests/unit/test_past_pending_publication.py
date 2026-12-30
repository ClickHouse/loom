"""The integration suite's resend of a committed write whose rows have yet to land sends
again only a 503 `PUBLICATION_PENDING` that says `committed`, until a deadline."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, cast

import httpx
import pytest

from tests.integration import _resources
from tests.integration import test_cross_principal_leakage as leakage
from tests.integration._resources import past_pending_publication_sync


def _refused(status: int, code: str, **more: Any) -> httpx.Response:
    return httpx.Response(status, json={"detail": {"code": code, "message": "m", **more}})


_PENDING = _refused(503, "PUBLICATION_PENDING", committed=True)


class _Server:
    """Answers each send with the next of `answers`, the last one from then on."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.sends = 0

    def __call__(self) -> httpx.Response:
        self.sends += 1
        return self.answers[min(self.sends, len(self.answers)) - 1]


class _Clock:
    """The helper's clock, which only its own waits move."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(_resources, "time", clock)
    return clock


def test_a_committed_write_is_sent_again_until_its_rows_land(clock: _Clock) -> None:
    # Fails when the first refusal is returned to the caller.
    done = httpx.Response(200, json={"registered": True})
    server = _Server(_PENDING, _PENDING, done)

    assert past_pending_publication_sync(server) is done
    assert (server.sends, clock.now) == (3, 2.0)


@pytest.mark.parametrize(
    "answer",
    [
        _refused(503, "PUBLICATION_PENDING"),
        _refused(503, "PUBLICATION_PENDING", committed=False),
        _refused(503, "OVERLOADED", committed=True),
        _refused(503, "MIRROR_BEHIND", retry_after_s=1),
        _refused(500, "PUBLICATION_PENDING", committed=True),
        httpx.Response(503, json={"detail": "starting"}),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(200, json={"registered": True}),
    ],
    ids=[
        "no-word-of-a-commit",
        "not-committed",
        "overloaded",
        "mirror-behind",
        "the-code-under-500",
        "a-503-whose-detail-is-text",
        "a-503-with-no-json",
        "a-200",
    ],
)
def test_any_other_answer_is_returned_after_one_send(answer: httpx.Response, clock: _Clock) -> None:
    # Fails when the resend covers another 503: that would hide a server that refuses.
    server = _Server(answer)

    assert past_pending_publication_sync(server) is answer
    assert (server.sends, clock.now) == (1, 0.0)


def test_rows_that_never_land_leave_the_refusal_at_the_deadline(clock: _Clock) -> None:
    # Fails when the helper sends without a bound, or hides the last refusal.
    server = _Server(_PENDING)

    assert past_pending_publication_sync(server, within=5.0) is _PENDING
    assert (server.sends, clock.now) == (6, 5.0)


_TEAM = leakage._NotedTeam(cast(Any, None), {})


@pytest.mark.parametrize(
    ("ends", "made", "raised"),
    [
        ([leakage._CaptureUnpublished("503"), None], 2, None),
        ([AssertionError("another refusal")], 1, AssertionError),
        ([leakage._CaptureUnpublished("503")] * 9, 4, leakage._CaptureUnpublished),
    ],
    ids=["a-new-team", "another-refusal", "the-deadline"],
)
def test_a_team_whose_capture_is_unpublished_is_made_anew(
    monkeypatch: pytest.MonkeyPatch,
    ends: list[AssertionError | None],
    made: int,
    raised: type[AssertionError] | None,
) -> None:
    # Fails when a team that may lack its chunks is used, when another refusal starts a new
    # team, or when nothing bounds the teams made.
    clock, teams = _Clock(), []

    def once(*_: Any, **__: Any) -> leakage._NotedTeam:
        teams.append(clock.now)
        clock.sleep(20.0)
        if (end := ends[len(teams) - 1]) is not None:
            raise end
        return _TEAM

    monkeypatch.setattr(leakage, "time", clock)
    monkeypatch.setattr(leakage, "_noted_team_once", once)
    with pytest.raises(raised) if raised else nullcontext():
        assert leakage._seed_noted_team("", None, noted=True, within=70.0) is _TEAM
    assert len(teams) == made
