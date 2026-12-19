"""`loom code backfill` refuses to write while the branch's chunk-id seed cannot be read.

Rows written without it would take their chunk ids from the branch name and lose the ids
copied from the base. The run refuses before its first write.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_cli_backfill_second_pass import _backfill, _harness


def test_a_backfill_whose_seed_read_failed_refuses_to_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.code.app.index import seed_state

    store, plan = _harness(monkeypatch, tmp_path, ["a.py"])

    async def _down(org: str, ns: str) -> dict[str, Any]:
        raise RuntimeError("seed documents unavailable")

    monkeypatch.setattr(seed_state, "body", _down)
    # The state store itself can be written; only the seed read failed.
    assert _backfill() == 2
    assert "chunk-id seed" in capsys.readouterr().err
    assert plan["batches"] == [] and not store.state  # no write ran
