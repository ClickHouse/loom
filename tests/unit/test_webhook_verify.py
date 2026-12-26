"""The Standard Webhooks inbound check: a delivery is proven only by a fresh timestamp, a
well-formed id and a `v1` signature over its exact bytes, and each refusal names its check
and never a value."""

from __future__ import annotations

import pytest

from server.core import webhooks

SECRET = b"a-signing-key-of-25-bytes"
NOW = 1_767_000_000
BODY = b'{"type":"message.posted"}'


def _headers(
    *, msg_id: str = "msg_2b7f", timestamp: int = NOW, body: bytes = BODY, secret: bytes = SECRET
) -> dict[str, str]:
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": webhooks.sign(secret, msg_id=msg_id, timestamp=timestamp, body=body),
    }


def _refusal(headers: dict[str, str], body: bytes = BODY, secret: bytes = SECRET) -> str:
    with pytest.raises(webhooks.WebhookRefused) as refused:
        webhooks.verify(secret, headers, body, now=NOW)
    return str(refused.value)


def test_a_delivery_signed_by_sign_verifies() -> None:
    event = webhooks.verify(SECRET, _headers(), BODY, now=NOW + 300)
    assert event == webhooks.VerifiedEvent("msg_2b7f", NOW)


def test_any_v1_entry_may_match_and_other_versions_are_ignored() -> None:
    headers = _headers()
    good = headers["webhook-signature"]
    # A rotated key's signature first, then ours: the second entry proves it.
    other = webhooks.sign(b"another-key-of-24-bytes!", msg_id="msg_2b7f", timestamp=NOW, body=BODY)
    headers["webhook-signature"] = f"{other} {good}"
    assert webhooks.verify(SECRET, headers, BODY, now=NOW).msg_id == "msg_2b7f"
    # Our digest under another version is no proof.
    headers["webhook-signature"] = "v2," + good.removeprefix("v1,")
    assert _refusal(headers) == "no matching signature"


def test_a_timestamp_past_the_tolerance_is_refused() -> None:
    assert _refusal(_headers(timestamp=NOW - 301)) == "timestamp outside tolerance"
    assert _refusal(_headers(timestamp=NOW + 301)) == "timestamp outside tolerance"


@pytest.mark.parametrize("stamp", ["0", f"0{NOW}", f"{NOW}.0", f"-{NOW}", " 1", "1" * 13])
def test_a_timestamp_that_is_not_plain_digits_is_refused(stamp: str) -> None:
    headers = _headers()
    headers["webhook-timestamp"] = stamp
    assert _refusal(headers) == "bad timestamp"


def test_an_id_outside_its_bounds_is_refused() -> None:
    assert _refusal(_headers(msg_id="m" * 129)) == "bad id"
    assert _refusal(_headers(msg_id="msg 2b7f")) == "bad id"
    assert webhooks.verify(SECRET, _headers(msg_id="m" * 128), BODY, now=NOW)


def test_only_the_first_eight_signatures_are_compared() -> None:
    headers = _headers()
    good = headers["webhook-signature"]
    wrong = "v1," + "A" * 44
    headers["webhook-signature"] = " ".join([wrong] * 8 + [good])
    assert _refusal(headers) == "no matching signature"
    headers["webhook-signature"] = " ".join([wrong] * 7 + [good])
    assert webhooks.verify(SECRET, headers, BODY, now=NOW)


def test_an_empty_secret_or_a_missing_header_proves_nothing() -> None:
    # Named apart, so a setup whose stored secret is empty does not blame the sender.
    assert _refusal(_headers(), secret=b"") == "no secret"
    for name in ("webhook-id", "webhook-timestamp", "webhook-signature"):
        headers = _headers()
        del headers[name]
        assert _refusal(headers) == "missing header"


def test_a_body_changed_by_one_byte_is_refused() -> None:
    assert _refusal(_headers(), body=BODY[:-1] + b" ") == "no matching signature"


def test_a_refusal_names_no_value() -> None:
    headers = _headers(msg_id="secret-looking-id")
    for refusal in (
        _refusal(headers, body=b"other"),
        _refusal({**headers, "webhook-timestamp": "1"}),
    ):
        assert "secret-looking-id" not in refusal and "other" not in refusal
