"""dev/restore_connected_accounts.py names a restore refusal and nothing else."""

from __future__ import annotations

from typing import Any

import pytest

from dev import restore_connected_accounts as script
from server.knowledge.app.connected_restore import RestoreRefused


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (RestoreRefused("worker source history requires worker-aware restore"), True),
        (ValueError("a stored value: secret-marker"), False),
    ],
)
def test_the_script_names_a_refusal_and_never_another_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    shown: bool,
) -> None:
    def failing(run: Any, *, org_free: Any) -> int:
        raise error

    monkeypatch.setattr(script, "run_connected", failing)
    assert script.main(["--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "restore cleanup failed" in err
    assert (str(error) in err) is shown
    assert "secret-marker" not in err
