"""dev/restore_connected_accounts.py names a refusal, and only the type of any other error."""

from __future__ import annotations

from typing import Any

import pytest

from dev import restore_connected_accounts as script
from server.knowledge.domain.restore import RestoreRefused


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (RestoreRefused("worker source history requires worker-aware restore"), True),
        (ValueError("a stored value: secret-marker"), False),
    ],
)
def test_the_script_names_a_refusal_and_only_the_type_of_another_error(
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
    # Any other error shows its type only: its message can quote a stored value.
    assert "secret-marker" not in err and (shown or "ValueError" in err)
