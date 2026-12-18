"""`outbound_hosts_mode=enforce` waits for the fleet: a save is refused (409,
`fleet_not_ready`) while a live process runs a release without the outbound host check,
with nothing stored or audited; report, off, a clear and an invalid value need no read."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import hosts, settings_overrides
from server.core.errors import PreconditionFailedError, ValidationError
from server.insights.app import setting_gates, settings_changes


class _Fleet:
    def __init__(self, at: bool) -> None:
        self.at = at
        self.reads: list[int] = []

    async def __call__(self, ch: Any, migration: int) -> bool:
        self.reads.append(migration)
        return self.at


def _fleet(monkeypatch: pytest.MonkeyPatch, at: bool) -> _Fleet:
    fleet = _Fleet(at)
    monkeypatch.setattr(setting_gates.machines, "fleet_at", fleet)
    return fleet


@pytest.mark.asyncio
async def test_enforce_is_refused_while_an_older_process_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    with pytest.raises(PreconditionFailedError) as refused:
        await setting_gates.refuse_early("outbound_hosts_mode", "Enforce", clear=False, ch=object())
    assert refused.value.status_code == 409
    body = refused.value.to_detail()
    assert body.get("reason") == "fleet_not_ready" and body.get("setting") == "outbound_hosts_mode"
    assert "once the rollout ends" in str(refused.value)
    assert fleet.reads == [hosts.EGRESS_MIGRATION]


@pytest.mark.asyncio
async def test_enforce_saves_once_every_process_runs_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = _fleet(monkeypatch, at=True)
    await setting_gates.refuse_early("outbound_hosts_mode", "enforce", clear=False, ch=object())
    assert fleet.reads == [hosts.EGRESS_MIGRATION]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value", "clear"),
    [
        ("outbound_hosts_mode", "report", False),
        ("outbound_hosts_mode", "off", False),
        ("outbound_hosts_mode", None, True),
        ("outbound_hosts_allowlist", "api.example.com", False),
        ("http_client_timeout_s", 30, False),
    ],
)
async def test_what_an_older_process_handles_alike_needs_no_read(
    name: str, value: Any, clear: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    await setting_gates.refuse_early(name, value, clear=clear, ch=object())
    assert fleet.reads == []


@pytest.mark.asyncio
async def test_an_invalid_value_is_refused_by_its_own_check_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = _fleet(monkeypatch, at=False)
    with pytest.raises(ValidationError):
        await setting_gates.refuse_early("outbound_hosts_mode", "block", clear=False, ch=object())
    assert fleet.reads == []


@pytest.mark.asyncio
async def test_a_refused_change_stores_and_audits_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fleet(monkeypatch, at=False)
    stored: list[str] = []

    async def change(name: str, *args: Any, **kwargs: Any) -> Any:
        stored.append(name)
        raise AssertionError("stored")

    async def emit(*args: Any, **kwargs: Any) -> None:
        stored.append("audit")

    monkeypatch.setattr(settings_overrides, "change", change)
    monkeypatch.setattr(settings_changes.audit, "emit", emit)
    with pytest.raises(PreconditionFailedError):
        await settings_changes.change(
            "outbound_hosts_mode", "enforce", actor="admin@example.com", ch=object()
        )
    assert stored == []


def test_every_gated_setting_is_a_live_setting_with_a_migration() -> None:
    from server.settings import Settings
    from server.settings._live import is_live

    for name, gate in setting_gates.FLEET_GATED.items():
        field = Settings.model_fields[name]
        assert is_live(field), name
        assert gate.migration > 0
