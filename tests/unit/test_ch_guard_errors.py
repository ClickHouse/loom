"""Retirement callers distinguish a native guard refusal from echoed SQL."""

from __future__ import annotations

import time
from typing import Any

import pytest
from clickhouse_connect.driver._backend.httpcommon import build_http_error

from server.core import pg, rmt_carry
from server.core.errors import BackendUnavailableError
from server.knowledge.store import chunks
from server.memory.store import records


@pytest.mark.parametrize("caller", ["chunks", "records"])
@pytest.mark.parametrize("genuine", [False, True])
async def test_a_retirement_translates_only_its_actual_deadline_refusal(
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    genuine: bool,
) -> None:
    body = "Code: 395. DB::Exception: " + (
        "rmt carry deadline: while executing throwIf"
        if genuine
        else "other failure. SQL: throwIf(1, 'rmt carry deadline')"
    )
    native = build_http_error(500, "395", body, "scrub", "http://db.invalid", False)
    sent = []

    class RefusingCH:
        async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
            sent.append((sql, params, settings))
            raise native

    async def deadline(ch: Any) -> float:
        return 1_700_000_000.0

    monkeypatch.setattr(rmt_carry, "measured_send_deadline", deadline)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with rmt_carry.under_lease(time.monotonic() + 30):
        with pytest.raises(BackendUnavailableError if genuine else type(native)) as caught:
            if caller == "chunks":
                await chunks.mark_docs_superseded("o", "n", {"kb://a.md": 7}, ch=RefusingCH())
            else:
                await records.tombstone_decision_records(
                    "o",
                    "n",
                    ["k"],
                    version=7,
                    live=[],
                    ch=RefusingCH(),
                )
    if genuine:
        assert "too late" in str(caught.value)
    else:
        assert caught.value is native
    assert len(sent) == 1
    assert "throwIf(toUnixTimestamp64Milli(now64(3))" in sent[0][0]
