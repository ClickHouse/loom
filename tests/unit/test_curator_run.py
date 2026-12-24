"""Boundaries of a team review that runs in the CLI."""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from loom import curator_run as review

NOW = datetime(2025, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize("namespace", ["personal-bot", "col-me-x", "u-user-12345678", "*", ""])
async def test_personal_names_stop_before_reading(namespace: str) -> None:
    agent = SimpleNamespace(namespace=namespace, call=AsyncMock())
    with pytest.raises(ValueError, match="shared"):
        await review.run(agent, now=NOW)
    agent.call.assert_not_called()


def test_append_only_within_guide_limits() -> None:
    heading = "Title\r\n## Gotchas\r\n"
    tail = "## Reporting\r\nUse the inbox."
    body = heading + "- Older\r\n" * 9
    result = review.gotcha(body + tail, "Use a lease.")
    assert result == body + "- Use a lease.\r\n" + tail
    assert review.gotcha(result, "Use a lease.") == result
    for content in (result, heading + "\n" * 37, heading + heading, "# No section"):
        with pytest.raises(ValueError):
            review.gotcha(content, "A line")
    with pytest.raises(ValueError):
        review.gotcha(heading, "One\n## Another")


def test_hidden_and_low_confidence_queries() -> None:
    def row(query: str, score: float = 0.1) -> dict[str, Any]:
        return {"query": query, "abstain": False, "returned_scores": [score], "result_count": 1}

    result = {
        "rows": [row("How   often?"), row("how often?"), row(""), row(""), row("A", 1), row("A", 1)]
    }
    assert review.gaps(result, True)["repeated"] == [{"question": "how often?", "count": 2}]
    assert review.gaps(result, False) == {
        "reason": "",
        "at_limit": False,
        "withheld": 2,
        "repeated": [{"count": 2}],
    }


async def test_distinct_session_and_monthly_run_windows() -> None:
    def read(i: int, days: int, s: str) -> dict[str, Any]:
        return {
            "run_id": str(i),
            "started_at": (NOW - timedelta(days=days)).isoformat(),
            "session_id": s,
        }

    runs = [
        read(1, 0, "a"),
        read(2, 2, "a"),
        read(3, 4, "-"),
        read(4, 7, "b"),
        read(5, 8, "c"),
        read(6, 31, "d"),
    ]
    agent = SimpleNamespace(
        call=AsyncMock(return_value={"runs": runs, "total": 6, "coverage": {"complete": True}})
    )
    assert await review._usage(agent, "key", NOW) == (2, 5)
    agent.call.return_value["coverage"]["complete"] = False
    assert await review._usage(agent, "key", NOW) is None


def test_rotation_stops_if_a_pin_cannot_be_accounted_for() -> None:
    rows = [{"action": "keep", "memory_id": str(i), "runs": 10 - i} for i in range(5)]
    candidate = {"action": "pin", "sessions": 4, "runs": 8, "memory_id": "new"}
    assert not review._rotation([*rows[:4], candidate], 5)
    (choice,) = review._rotation([*rows, candidate], 5)
    assert choice["replace"] == rows[-1]


def test_wrong_namespace_and_old_guide_block_writes() -> None:
    report = {"org": "o", "namespace": "team", "created_at": NOW.isoformat(), "guide_revision": 2}
    for change in (
        {"org": "x"},
        {"namespace": "other"},
        {"guide_revision": 1},
        {"created_at": (NOW - timedelta(days=1)).isoformat()},
    ):
        with pytest.raises(ValueError):
            review._validate({**report, **change}, report, False)


def _report() -> dict[str, Any]:
    return {
        "mode": "preview",
        "primer": {"unavailable": "too_large"},
        "notes": [],
        "gaps": {"reason": "log_off", "repeated": [{"question": "private question"}]},
        "items": [
            {
                "memory_key": "private key",
                "action": "merge",
                "reason": "Read both",
                "cluster": {"canonical_value": "secret text"},
            }
        ],
    }


@pytest.mark.parametrize("code", [200, 500])
async def test_webhook_posts_only_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(code)

    client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    monkeypatch.setenv("LOOM_CURATOR_WEBHOOK_URL", "https://example.org/private-token")
    monkeypatch.setattr(review, "run", AsyncMock(return_value=_report()))
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    args = SimpleNamespace(
        plan=None,
        recover=None,
        choose=False,
        post=True,
        dry_run=True,
        weekly="bot",
        json=True,
        questions=True,
    )
    assert await review.command(None, args) == int(code == 500)
    output = capsys.readouterr()
    assert json.loads(output.out)["posted"] == (code == 200)
    assert "private-token" not in output.out + output.err
    assert len(calls) == 1 and "merge 1" in calls[0]["text"]
    assert "private" not in str(calls) and "secret text" not in str(calls)


async def test_choose_needs_a_deliberate_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = SimpleNamespace(call=AsyncMock(return_value={"content": "Our guide"}))
    for answer, selected in [("y", True), ("", False), ("no", False)]:
        report = _report()
        monkeypatch.setattr(sys, "stdin", io.StringIO(answer + "\n"))
        await review.choose(agent, report)
        assert report["items"][0]["selected"] is selected
