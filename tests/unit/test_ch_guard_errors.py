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

GENUINE = "Code: 395. DB::Exception: rmt carry deadline: while executing throwIf"
ECHOED = "Code: 395. DB::Exception: other failure. SQL: throwIf(1, 'rmt carry deadline')"


class RefusingCH:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.sent: list[str] = []

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        self.sent.append(sql)
        raise self.error


def _retire_chunks(ch: RefusingCH) -> Any:
    return chunks.mark_docs_superseded("o", "n", {"kb://a.md": 7}, ch=ch)


def _retire_records(ch: RefusingCH) -> Any:
    return records.tombstone_decision_records("o", "n", ["k"], version=7, live=[], ch=ch)


RETIREMENTS = [
    pytest.param(_retire_chunks, id="chunks"),
    pytest.param(_retire_records, id="records"),
]


async def _retire(monkeypatch: pytest.MonkeyPatch, retire: Any, ch: RefusingCH) -> None:
    async def deadline(ch: Any) -> float:
        return 1_700_000_000.0

    monkeypatch.setattr(rmt_carry, "measured_send_deadline", deadline)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with rmt_carry.under_lease(time.monotonic() + 30):
        await retire(ch)


def _native(body: str) -> Exception:
    return build_http_error(500, "395", body, "scrub", "http://db.invalid", False)


@pytest.mark.parametrize("retire", RETIREMENTS)
async def test_a_genuine_deadline_refusal_becomes_a_retry(
    monkeypatch: pytest.MonkeyPatch, retire: Any
) -> None:
    ch = RefusingCH(_native(GENUINE))
    with pytest.raises(BackendUnavailableError, match="too late"):
        await _retire(monkeypatch, retire, ch)
    assert len(ch.sent) == 1
    assert "throwIf(toUnixTimestamp64Milli(now64(3))" in ch.sent[0]


@pytest.mark.parametrize("retire", RETIREMENTS)
async def test_an_error_echoing_the_guard_is_raised_as_itself(
    monkeypatch: pytest.MonkeyPatch, retire: Any
) -> None:
    native = _native(ECHOED)
    ch = RefusingCH(native)
    with pytest.raises(type(native)) as caught:
        await _retire(monkeypatch, retire, ch)
    assert caught.value is native
    assert len(ch.sent) == 1
