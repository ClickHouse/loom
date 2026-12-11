"""`loom restore-cleanup` runs the connected-account and crawl restore cleanup, names a
refusal, and only the type of any other error."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import app, restore
from server.knowledge.domain.restore import RestoreRefused


@pytest.mark.parametrize("apply", [False, True])
def test_the_command_runs_both_cleanups_under_its_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    runs: list[tuple[str, bool]] = []
    gates: list[Any] = []

    async def cleanup(ch: Any, *, apply: bool) -> None:
        runs.append(("cleanup", apply))

    def connected(run: Any, *, org_free: Any) -> int:
        import asyncio

        gates.append(org_free)
        return asyncio.run(run(object()))

    monkeypatch.setattr(restore, "_restore_private_sources", cleanup)
    monkeypatch.setattr(restore, "run_connected", connected)
    assert app.main(["restore-cleanup", *(["--apply"] if apply else [])]) == 0
    assert runs == [("cleanup", apply)]
    assert [g.kind for g in gates] == ["write" if apply else "read"]
    out = capsys.readouterr().out
    assert ("cleanup completed" in out) is apply and ("dry run" in out) is not apply


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (RestoreRefused("worker source history requires worker-aware restore"), True),
        (ValueError("a stored value: secret-marker"), False),
    ],
)
def test_the_command_names_a_refusal_and_only_the_type_of_another_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    shown: bool,
) -> None:
    def failing(run: Any, *, org_free: Any) -> int:
        raise error

    monkeypatch.setattr(restore, "run_connected", failing)
    assert app.main(["restore-cleanup", "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "restore check failed" in err and "keep the deployment stopped" in err
    assert (str(error) in err) is shown
    # Any other error shows its type only: its message can quote a stored value.
    assert "secret-marker" not in err and (shown or "ValueError" in err)
