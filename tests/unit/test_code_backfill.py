"""`loom code backfill` refuses to write while the chunk-id seeds were never read.

A cold process whose first seed read fails cannot tell which namespaces keep an inherited
seed: rows written then would take their chunk ids from the branch name and lose the ids
copied from the base. The run refuses before its first write.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_cli_backfill_second_pass import _backfill, _harness


def test_a_backfill_whose_first_seed_read_failed_refuses_to_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.code.app.index import id_seed, seed_state

    store, plan = _harness(monkeypatch, tmp_path, ["a.py"])
    id_seed.reset()  # cold process: no read of the seed documents has succeeded

    async def _down() -> dict[str, Any]:
        raise RuntimeError("seed documents unavailable")

    monkeypatch.setattr(seed_state, "read_all_versioned", _down)
    # The state store itself can be written; only the seed read failed.
    assert _backfill() == 2
    assert "chunk-id seed" in capsys.readouterr().err
    assert plan["batches"] == [] and not store.state  # no write ran
    assert id_seed.unknown()
