"""The documented meaning of `CodeRepoPinOutput.settled` (and the rollback step that
reads it): false while the switch the call wrote is not yet read by every process, after a
pin as after an unpin; a repeated pin answers true at once, because the branch is already
pinned, whether or not the fleet has read the switch."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.api.models_repos import CodeRepoPinInput, CodeRepoPinOutput
from server.code.app import repo_pin
from server.code.app.index.store_control.keeper import pin as store_pin


def _meaning() -> str:
    return " ".join((CodeRepoPinOutput.model_fields["settled"].description or "").split())


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_a_switch_the_fleet_has_not_read_is_unsettled_for_a_pin_and_an_unpin(
    monkeypatch: pytest.MonkeyPatch, pinned: bool
) -> None:
    monkeypatch.setattr(repo_pin, "require_code_intel", lambda: None)
    monkeypatch.setattr(repo_pin, "_require_same_org", lambda org: None)
    monkeypatch.setattr(repo_pin.reg, "read_stores", AsyncMock())
    toggle = AsyncMock(return_value=store_pin.SWITCHING)
    monkeypatch.setattr(store_pin, "pin" if pinned else "unpin", toggle)
    out = await repo_pin.handle_code_repo_pin(
        CodeRepoPinInput(org="o", namespace="code-b", pinned=pinned)
    )
    assert out.settled is False


@pytest.mark.parametrize("phrase", ["after a pin", "after an unpin", "a repeated pin answers true"])
def test_the_documented_meaning_covers_both_toggles_and_a_repeated_pin(phrase: str) -> None:
    assert phrase in _meaning()
