"""A pagination cursor round-trips; one the server did not issue is a 422, not a 500, and a
sealed one tells its holder nothing of the position it carries."""

from __future__ import annotations

import base64
from datetime import datetime

import pytest

from server.core.cursors import (
    decode_bound_key,
    decode_cursor,
    encode_bound_key,
    encode_cursor,
    open_bound,
    seal_bound,
)
from server.core.errors import ValidationError


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def test_round_trip() -> None:
    ts = datetime(2026, 3, 1, 12, 0, 0, 123456)
    assert decode_cursor(encode_cursor(ts, "req|with-pipe")) == (ts, "req|with-pipe")


@pytest.mark.parametrize(
    "cursor",
    [
        "abc",  # bad padding
        "not-a-cursor!",  # not base64
        "é",  # not ASCII
        "",  # empty timestamp
        _b64(b"notadate|x"),  # decodes, timestamp does not parse
        _b64(b"\xff\xfe"),  # decodes, not UTF-8
    ],
)
def test_malformed_cursor_is_a_validation_error(cursor: str) -> None:
    with pytest.raises(ValidationError) as ei:
        decode_cursor(cursor)
    assert ei.value.status_code == 422
    assert ei.value.code == "VALIDATION_FAILED"


def test_a_key_cursor_reads_back_only_in_its_scope() -> None:
    cursor = encode_bound_key(("admin.users", "o"), "ann|with-pipe")
    assert decode_bound_key(cursor, ("admin.users", "o")) == "ann|with-pipe"
    edited = _b64(base64.urlsafe_b64decode(cursor)[:-1] + b"x")
    for scope, sent in [(("admin.users", "other"), cursor), (("admin.users", "o"), edited)]:
        with pytest.raises(ValidationError):
            decode_bound_key(sent, scope)
    with pytest.raises(ValidationError):
        decode_bound_key("not-a-cursor!", ("admin.users", "o"))


def test_a_sealed_cursor_reads_back_only_in_its_scope_and_hides_its_length() -> None:
    scope = ("audit.list", "o")
    short = seal_bound("p", scope, ["2030-01-01T00:00:00", "r"])
    long = seal_bound("p", scope, ["2030-01-01T00:00:00.123456+00:00", "r" * 120])
    assert open_bound("p", scope, short) == ["2030-01-01T00:00:00", "r"]
    assert len(short) == len(long)
    assert b"2030" not in short.encode() + base64.urlsafe_b64decode(short)
    middle = len(short) // 2
    edited = short[:middle] + ("A" if short[middle] != "A" else "B") + short[middle + 1 :]
    for purpose, bound, sent in [
        ("p", ("audit.list", "other"), short),
        ("other", scope, short),
        ("p", scope, edited),
        ("p", scope, encode_bound_key(scope, "r")),
    ]:
        with pytest.raises(ValidationError):
            open_bound(purpose, bound, sent)
