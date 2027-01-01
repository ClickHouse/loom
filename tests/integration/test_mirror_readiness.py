"""A settings write of the mirrored sources switch waits for mirror readiness: while
readiness is not green it is refused naming the prerequisites that are not green and the
restart step, and once green it meets the refusal of every setting read at startup. The
server's own readiness decides which, as Deployment settings shows it. In this process,
against its ClickHouse, a prerequisite turned red keeps mirrored sources off with the
switch on, and the refusal, `loom doctor` and Deployment settings name it alike."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration._in_process import run
from tests.unit._fleet import lowest_live

SWITCH = "knowledge_mirrored_sources_enabled"
RESTART = "set LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED and restart"


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        yield c


async def test_a_switch_write_waits_for_readiness_and_names_what_is_not_green(
    http: httpx.AsyncClient,
) -> None:
    listed = await http.post("/v1/admin/settings.list", json={"prefix": SWITCH})
    assert listed.status_code == 200, listed.text
    readiness = listed.json()["mirror_readiness"]
    names = {p["name"] for p in readiness["prerequisites"]}
    assert {"census_complete", "sinks_checked", "fleet_mark"} <= names
    assert readiness["summary"].startswith(readiness["state"])

    written = await http.post("/v1/admin/settings.set", json={"name": SWITCH, "value": True})
    if readiness["state"] == "green":
        assert written.status_code == 422, written.text
        assert "read once at startup" in written.text
        return
    assert written.status_code == 409, written.text
    detail = written.json()["detail"]
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["reason"] == "mirror_readiness_red"
    assert detail["setting"] == SWITCH
    # Readiness is evaluated again for the write: what it names is among the listed ones.
    assert detail["red"] and set(detail["red"]) <= names
    assert detail["message"].endswith(RESTART)


def test_a_red_prerequisite_keeps_mirrors_off_and_every_surface_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the switch on, every replica current and one prerequisite red: the switch's
    settings write is refused 409 naming it, this replica serves no mirrored source and
    takes no new one, and `loom doctor` prints the line Deployment settings shows, which
    names it. The fleet is read as current, since this process sends no heartbeat."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.cli import doctor
    from server.core import ch, instances
    from server.core.errors import PreconditionFailedError
    from server.insights.app import settings_changes
    from server.insights.app.admin_models import SettingsListInput
    from server.insights.app.admin_routes import admin_settings_list
    from server.knowledge.app import mirror_readiness
    from server.knowledge.app import sources as source_ops
    from server.knowledge.domain.sources import REASON_MIRRORED_SOURCES_OFF
    from server.settings import settings

    async def red() -> bool:
        return False

    held = mirror_readiness._registered["sinks_checked"]
    monkeypatch.setitem(
        mirror_readiness._registered, held.name, dataclasses.replace(held, check=red)
    )
    lowest_live(monkeypatch, instances.schema_version())
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(mirror_readiness, "_kept", (0.0, False))
    # The doctor is a process of its own, which runs its own event loop: another test may have
    # left this process's client connected on the session's loop.
    monkeypatch.setattr(ch, "_ch", ch.CHClient())

    async def surfaces() -> tuple[Any, ...]:
        with pytest.raises(PreconditionFailedError) as refused:
            await settings_changes.change(SWITCH, True, actor="admin:ops")
        listed = await admin_settings_list(SettingsListInput(prefix=SWITCH))
        return (
            refused.value,
            await mirror_readiness.state(),
            await mirror_readiness.serving(),
            listed,
        )

    try:
        printed = doctor._doctor_mirror_readiness_check()
        refused, readiness, serving, listed = run(surfaces)
    finally:
        instances._fleet.clear()
    assert readiness.not_green == ("sinks_checked",)
    answered = (refused.status_code, refused.extra["reason"], refused.extra["red"])
    assert answered == (409, "mirror_readiness_red", ["sinks_checked"])
    assert not serving and not mirror_readiness.serving_now()
    # What every add, update and assignment that needs a mirror reads.
    off = source_ops.mirror_refusal("a member-access source")
    assert off is not None and off.extra["reason"] == REASON_MIRRORED_SOURCES_OFF
    summary = mirror_readiness.describe(readiness)
    assert "sinks_checked not green" in summary
    assert printed == ("mirror_readiness", doctor.WARN, summary)
    shown = listed.mirror_readiness
    assert shown is not None and shown.summary == summary
    assert {p.name: p.state for p in shown.prerequisites}["sinks_checked"] == "red"
