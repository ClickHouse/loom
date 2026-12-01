"""A guard's throwIf refusal is told apart from errors that only quote its SQL."""

from __future__ import annotations

import itertools
import time
from typing import Any

import pytest
from clickhouse_connect.driver._backend.httpcommon import build_http_error
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import pg, rmt_carry
from server.core.ch import DEADLINE_MESSAGE, FENCE_MESSAGE
from server.core.ch_errors import is_throw_if_refusal
from server.core.errors import BackendUnavailableError
from server.memory.store import records

GUARDS = [FENCE_MESSAGE, DEADLINE_MESSAGE]
URL = "http://db.invalid:8123"


def _refusal(guard: str) -> str:
    return f"Code: 395. DB::Exception: {guard}"


@pytest.mark.parametrize(
    ("guard", "detail", "retried", "header", "ending"),
    itertools.product(
        GUARDS, [True, "scrub"], [False, True], ["395", None], [".", ": while executing throwIf"]
    ),
)
def test_every_shape_of_a_native_refusal_is_recognized(
    guard: str, detail: Any, retried: bool, header: str | None, ending: str
) -> None:
    body = f"{_refusal(guard)}{ending} (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO) (version 26.2.1)"
    assert is_throw_if_refusal(build_http_error(500, header, body, detail, URL, retried), guard)


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            lambda g: DatabaseError(f"Code: 395. DB::Exception: other SQL: {g}", code=395),
            id="other_throw",
        ),
        pytest.param(
            lambda g: DatabaseError(
                f"Code: 395. DB::Exception: other SQL: {_refusal(g)}", code=395
            ),
            id="nested_code",
        ),
        pytest.param(
            lambda g: DatabaseError(f"Code: 60. DB::Exception: x. SQL: throwIf(1, '{g}')", code=60),
            id="echoed_60",
        ),
        pytest.param(lambda g: DatabaseError(_refusal(g), code=60), id="wrong_code"),
        pytest.param(
            lambda g: DatabaseError(f"Code: 60. DB::Exception: {g}", code=395), id="wrong_body_code"
        ),
        pytest.param(lambda g: DatabaseError(_refusal(g) + "post", code=395), id="suffix"),
        pytest.param(lambda g: DatabaseError(_refusal(g) + " extra", code=395), id="extra_word"),
        pytest.param(lambda g: RuntimeError(_refusal(g)), id="untyped"),
        pytest.param(
            lambda g: build_http_error(500, "395", _refusal(g), False, URL, False), id="generic"
        ),
        pytest.param(lambda g: DatabaseError("", code=395), id="empty"),
        pytest.param(
            lambda g: DatabaseError("Code: 395. DB::Exception: rmt carry", code=395), id="truncated"
        ),
        pytest.param(lambda g: DatabaseError("SQL: " + _refusal(g), code=395), id="other_prefix"),
        pytest.param(
            lambda g: build_http_error(
                500, None, f"Code: 395. DB::Exception: other SQL: {_refusal(g)}", True, URL, False
            ),
            id="missing_header_other",
        ),
    ],
)
def test_an_error_that_only_resembles_a_refusal_is_not_one(guard: str, error: Any) -> None:
    assert not is_throw_if_refusal(error(guard), guard)


class RefusingCH:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.sent: list[str] = []

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        self.sent.append(sql)
        raise self.error


async def _tombstone(monkeypatch: pytest.MonkeyPatch, ch: RefusingCH) -> None:
    async def deadline(ch: Any) -> float:
        return 1_700_000_000.0

    monkeypatch.setattr(rmt_carry, "measured_send_deadline", deadline)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with rmt_carry.under_lease(time.monotonic() + 30):
        await records.tombstone_decision_records("o", "n", ["k"], version=7, live=[], ch=ch)


async def test_a_late_tombstone_becomes_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    body = f"{_refusal(DEADLINE_MESSAGE)}: while executing throwIf"
    ch = RefusingCH(build_http_error(500, "395", body, "scrub", URL, False))
    with pytest.raises(BackendUnavailableError, match="too late"):
        await _tombstone(monkeypatch, ch)
    assert len(ch.sent) == 1
    assert "throwIf(toUnixTimestamp64Milli(now64(3))" in ch.sent[0]


async def test_a_tombstone_error_echoing_the_guard_is_raised_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = f"Code: 395. DB::Exception: other. SQL: throwIf(1, '{DEADLINE_MESSAGE}')"
    native = build_http_error(500, "395", body, "scrub", URL, False)
    with pytest.raises(type(native)) as caught:
        await _tombstone(monkeypatch, RefusingCH(native))
    assert caught.value is native
