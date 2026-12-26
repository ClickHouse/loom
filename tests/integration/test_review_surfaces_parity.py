"""The dashboard's Decisions tab and `loom review` list the same decisions: for each origin
chip, All included, the queue the tab reads (decision.review_queue with `origin`, none for
All) holds what `loom review list --origin <origin> --json` prints, in the same order and
with the same counts. And `loom review correct --owner` stores the owner the tab's Edit and
confirm… stores, with the same basis and review record.

A defect these fail on: a chip that sends another filter than the command, a command that
lists another window or origin than the tab, or a correction that stores its owner
otherwise from one surface than from the other.

Runs against a server (LOOM_BASE_URL) with its ClickHouse (LOOM_CH_HOST); skips without.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from server.knowledge.domain.discussion import Participant
from tests.integration._resources import unique_org
from tests.integration.test_review_queue import QUEUE, _meeting, _People

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
WRITER = "writer@acme.com"
# The tab's chips, as the origin each sends; All sends none.
CHIPS: tuple[str | None, ...] = (None, "meeting", "chat", "email", "issue", "document")


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("review-parity")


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


async def test_each_chip_lists_what_the_command_prints(
    org: str,
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = "planning"
    ana = Participant("Ana Ruiz", ANA, "zoom-user-1")
    await _meeting(org, ns, "Weekly planning", 3, ana)
    await _meeting(org, ns, "Design sync", 1, mined=True)
    people = _People(control_plane_url, org, ns, mint_test_token)
    token = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject=ANA, is_service_account=False
    )
    listed = 0
    for origin in CHIPS:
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
        listed += len(tab["rows"])
    # All and Meetings list the two meeting decisions; the other chips none.
    assert listed == 4


async def test_correct_owner_stores_the_same_field_from_either_surface(
    org: str,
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
