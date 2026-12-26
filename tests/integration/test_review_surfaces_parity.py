"""decision.review_queue, which the dashboard's Decisions tab reads, and `loom review` list
the same decisions: for each origin, and with none, the queue holds what `loom review list
--origin <origin> --json` prints, in the same order and with the same counts. And `loom
review correct --owner` stores the owner the tab's Edit and confirm… stores, with the same
basis, review record and `decision.review` audit row. What each chip sends is the
dashboard's own test.

A defect these fail on: a command that lists another window or origin than the op, or a
correction that stores or audits its owner otherwise from one surface than from the other.

Runs against a server (LOOM_BASE_URL) with its ClickHouse (LOOM_CH_HOST); skips without.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.discussion import Participant
from tests.integration import _reviews as rv
from tests.integration._eventually import eventually
from tests.integration.test_review_queue import (  # noqa: F401 — `org` is the fixture
    QUEUE,
    _meeting,
    _People,
    org,
)

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
WRITER = "writer@acme.com"
# The origins the tab's chips send; All sends none.
ORIGINS = ("meeting", "chat", "email", "issue", "document")
# The audit subject's fields that name one review: its decision, record and hashes.
PER_REVIEW = frozenset({"memory_id", "review_id", "sha256_before", "sha256_after"})


async def _cli(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, token: str, *argv: str
) -> dict[str, Any]:
    """`loom <argv> --json` as the person `token` names; its printed answer."""
    from loom import cli

    monkeypatch.setenv("LOOM_API_KEY", token)
    capsys.readouterr()
    code = await asyncio.to_thread(cli.main, [*argv, "--json"], "loom")
    out, err = capsys.readouterr()
    assert code == 0, err
    answer: dict[str, Any] = json.loads(out)
    return answer


async def test_each_origin_lists_what_the_command_prints(
    org: str,  # noqa: F811
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = "planning"
    ana = Participant("Ana Ruiz", ANA, "zoom-user-1")
    await _meeting(org, ns, "Weekly planning", 3, ana)
    await _meeting(org, ns, "Design sync", 1, mined=True)
    # And one decision of each other mined origin.
    rv.open_fleet(monkeypatch)
    said = utc_now().replace(microsecond=0) - timedelta(days=2)
    for origin in ORIGINS[1:]:
        await rv.mined(org, ns, origin, said=said)
    seeded = ("meeting", *ORIGINS)
    people = _People(control_plane_url, org, ns, mint_test_token)
    token = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject=ANA, is_service_account=False
    )
    for origin in (None, *ORIGINS):
        tab = await people.call(ANA, QUEUE, limit=20, **({"origin": origin} if origin else {}))
        printed = await _cli(
            capsys,
            monkeypatch,
            token,
            "review",
            "list",
            "--namespace",
            ns,
            "--org",
            org,
            "--server",
            control_plane_url,
            *(("--origin", origin) if origin else ()),
        )
        assert [r["memory_id"] for r in tab["rows"]] == [r["memory_id"] for r in printed["rows"]]
        assert (tab["total"], tab["older_total"]) == (printed["total"], printed["older_total"])
        assert [r.get("kinds") for r in tab["rows"]] == [r.get("kinds") for r in printed["rows"]]
        # All lists every decision and each origin its own: none compares two empty lists.
        listed = sorted(r["origin"] for r in tab["rows"])
        assert listed == sorted(o for o in seeded if origin in (None, o)), origin


async def test_correct_owner_stores_the_same_field_from_either_surface(
    org: str,  # noqa: F811
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = "planning"
    _, _, by_tab = await _meeting(org, ns, "Weekly planning", 2)
    _, _, by_cli = await _meeting(org, ns, "Design sync", 1)
    people = _People(control_plane_url, org, ns, mint_test_token)
    sha = {mid: await people.waiting_sha(mid) for mid in (by_tab, by_cli)}

    # The tab's Edit and confirm… sends the owner alone.
    await people.review(
        WRITER, by_tab, "correct", if_match_sha256=sha[by_tab], fields={"owner": "Dana Lee"}
    )
    token = mint_test_token(
        org=org, namespaces=[ns], roles=["writer"], subject=WRITER, is_service_account=False
    )
    await _cli(
        capsys,
        monkeypatch,
        token,
        "review",
        "correct",
        by_cli,
        "--namespace",
        ns,
        "--org",
        org,
        "--server",
        control_plane_url,
        "--owner",
        "Dana Lee",
        "--sha256",
        sha[by_cli],
        "--apply",
    )

    stored = []
    for mid in (by_tab, by_cli):
        row = await people.call(WRITER, "memory.get_by_id", memory_id=mid, include_reviews=True)
        (review,) = [r for r in row["reviews"] if r["action"] == "correct"]
        stored.append((row.get("owner"), row.get("owner_basis"), review["fields"], review["actor"]))
    assert stored[0] == stored[1], stored
    assert stored[0][:2] == ("Dana Lee", "reviewed") and stored[0][3] == f"human:{WRITER}"

    # Each review's audit row, which the call does not wait for: the same actor and subject
    # but the fields that name the review.
    async def audited() -> dict[str, dict[str, Any]]:
        page = await people.call(WRITER, "audit.list", event_type="decision.review", limit=20)
        rows: dict[str, dict[str, Any]] = {}
        for r in page["rows"]:
            subject = json.loads(r["subject"])
            if subject.get("memory_id") in (by_tab, by_cli):
                rows[subject["memory_id"]] = {**subject, "actor": r["actor"]}
        return rows if len(rows) == 2 else {}

    rows = await eventually(audited, description="both reviews' audit rows")
    shapes = [
        {k: v for k, v in rows[mid].items() if k not in PER_REVIEW} for mid in (by_tab, by_cli)
    ]
    assert set(rows[by_tab]) == set(rows[by_cli]) and shapes[0] == shapes[1], rows
    assert (shapes[0]["action"], shapes[0]["changed"]) == ("correct", True), shapes[0]
