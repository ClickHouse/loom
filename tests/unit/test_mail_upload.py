"""Mail uploads: `.eml` and `.mbox` files read into the messages the mail composer threads,
with attachments named and sized but never read."""

from __future__ import annotations

import base64
import sys
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from server.knowledge.domain import mail_upload
from server.knowledge.domain.kinds.mail import EmailAddress, compose_thread, thread_records
from server.knowledge.domain.mail_upload import MailUploadInvalid, parse_eml, parse_mbox

ATTACHED = b"\x00\x01attachment-bytes-never-read" * 100


def _eml(*headers: str, body: str = "Hello.", content_type: str = "text/plain") -> bytes:
    head = [
        "From: Ana Ruiz <Ana@Example.com>",
        "To: Team <team@example.com>",
        "Date: Tue, 4 Mar 2025 10:30:00 +0100",
        "Subject: Launch plan",
        *headers,
        "MIME-Version: 1.0",
        f"Content-Type: {content_type}",
    ]
    return ("\r\n".join(head) + "\r\n\r\n" + body.replace("\n", "\r\n")).encode()


def _multipart() -> bytes:
    encoded = base64.encodebytes(ATTACHED).decode()
    body = f"""--outer
Content-Type: multipart/alternative; boundary="inner"

--inner
Content-Type: text/plain; charset=utf-8

The plain words.
--inner
Content-Type: text/html; charset=utf-8

<p>The HTML words.</p>
--inner--
--outer
Content-Type: application/pdf; name="plan.pdf"
Content-Disposition: attachment; filename="plan.pdf"
Content-Transfer-Encoding: base64

{encoded}
--outer--
"""
    return _eml(
        'Cc: "Ode, Ben" <ben@example.com>',
        "Bcc: hidden@example.com",
        "Message-ID: <m1@example.com>",
        "In-Reply-To: <m0@example.com>",
        "References: <r0@example.com> <m0@example.com>",
        "Auto-Submitted: no",
        "X-Mailer: acme",
        body=body,
        content_type='multipart/mixed; boundary="outer"',
    )


def test_an_eml_file_is_one_message_with_its_plain_text_and_its_attachment_names() -> None:
    m = parse_eml(_multipart())
    assert (m.message_id, m.conversation_id, m.in_reply_to, m.references) == (
        "m1@example.com",
        "",
        "m0@example.com",
        ("r0@example.com", "m0@example.com"),
    )
    assert m.subject == "Launch plan"
    assert m.sender == EmailAddress("Ana Ruiz", "ana@example.com")
    assert m.to == (EmailAddress("Team", "team@example.com"),)
    assert m.cc == (EmailAddress("Ode, Ben", "ben@example.com"),)
    assert "hidden" not in repr(m)
    assert m.sent_at == datetime(2025, 3, 4, 9, 30, tzinfo=UTC)
    assert m.body_text == "The plain words."
    assert m.headers == {"auto-submitted": "no"}
    assert (m.content_type, m.encrypted, m.url) == ("multipart/mixed", False, "")
    assert m.attachments == (("plan.pdf", len(ATTACHED)),)


def test_no_attachment_byte_reaches_a_message() -> None:
    m = parse_eml(_multipart())
    held = repr(m)
    assert "attachment-bytes" not in held
    assert base64.encodebytes(ATTACHED).decode()[:40] not in held


def test_an_html_only_body_is_kept_as_received_for_the_extractor() -> None:
    html = "<div>Hi&nbsp;team,</div>\n<blockquote>Can we?</blockquote>"
    m = parse_eml(_eml(body=html, content_type="text/html; charset=utf-8"))
    assert (m.body_text, m.body_html) == ("", html)
    assert parse_eml(_multipart()).body_html == ""
    with pytest.raises(ValueError, match="HTML body"):
        compose_thread(thread_records([m]).records[0])
    composed = compose_thread(
        thread_records([replace(m, body_text="Hi team,", body_html="")]).records[0]
    )
    assert "Hi team," in composed.text


def test_an_encrypted_message_keeps_no_text_and_names_no_attachment() -> None:
    sealed = _eml(
        "Content-Disposition: attachment; filename=smime.p7m",
        "Content-Transfer-Encoding: base64",
        body="MIAGCSqGSIb3DQEHA6CAMIACAQAxggHXMIIB0wIBADCBuzCBtTELMAkGA1UEBhMC",
        content_type="application/pkcs7-mime; smime-type=enveloped-data; name=smime.p7m",
    )
    m = parse_eml(sealed)
    assert (m.encrypted, m.body_text, m.attachments) == (True, "", ())
    inline = parse_eml(_eml(body="-----BEGIN PGP MESSAGE-----\nhQEMA\n-----END PGP MESSAGE-----"))
    assert (inline.encrypted, inline.body_text) == (True, "")
    wrapped = _eml(
        body="--b\nContent-Type: application/pgp-encrypted\n\nVersion: 1\n--b\n"
        "Content-Type: application/octet-stream\n\nciphertext\n--b--\n",
        content_type='multipart/encrypted; protocol="application/pgp-encrypted"; boundary="b"',
    )
    assert parse_eml(wrapped).encrypted


def test_an_attached_encrypted_file_is_listed_and_the_body_kept() -> None:
    body = f"""--outer
Content-Type: text/plain; charset=utf-8

The plain words.
--outer
Content-Type: application/pkcs7-mime; smime-type=signed-data; name="report.p7m"
Content-Disposition: attachment; filename="report.p7m"
Content-Transfer-Encoding: base64

{base64.encodebytes(ATTACHED).decode()}
--outer--
"""
    m = parse_eml(_eml(body=body, content_type='multipart/mixed; boundary="outer"'))
    assert (m.encrypted, m.body_text) == (False, "The plain words.")
    assert m.attachments == (("report.p7m", len(ATTACHED)),)


def test_a_message_without_an_id_reads_the_same_id_each_time() -> None:
    data = _eml()
    first, again = parse_eml(data), parse_eml(data)
    assert first.message_id == again.message_id
    assert first.message_id.startswith("sha256-")
    assert parse_eml(_eml(body="Other words.")).message_id != first.message_id


def test_a_date_without_a_zone_is_utc_and_an_unreadable_one_is_refused() -> None:
    no_zone = _eml(body="x").replace(b"+0100", b"-0000")
    assert parse_eml(no_zone).sent_at == datetime(2025, 3, 4, 10, 30, tzinfo=UTC)
    # Missing, malformed, and a date that lies past the year 9999 once read in UTC.
    for date in (b"", b"Date: soon\r\n", b"Date: Fri, 31 Dec 9999 23:30:00 -0100\r\n"):
        with pytest.raises(MailUploadInvalid, match="Date"):
            parse_eml(_eml().replace(b"Date: Tue, 4 Mar 2025 10:30:00 +0100\r\n", date))


def test_a_message_nested_past_the_recursion_limit_is_refused_by_its_place() -> None:
    depth = sys.getrecursionlimit()
    opened = "".join(
        f"--b{n}\nContent-Type: multipart/mixed; boundary=b{n + 1}\n\n" for n in range(depth)
    )
    closed = "".join(f"--b{n}--\n" for n in reversed(range(depth)))
    nested = _mbox_message(1, "", "MIME-Version: 1.0", "Content-Type: multipart/mixed; boundary=b0")
    data = _mbox_message(0, "Fine.") + nested + f"{opened}--b{depth}--\n{closed}".encode()
    with pytest.raises(MailUploadInvalid, match="^message 2: its parts or headers nest too deeply"):
        parse_mbox(data)
    # A header whose comments nest that deep is read as absent, as a malformed one is.
    deep = "(" * depth + ")" * depth
    m = parse_eml(_eml().replace(b"<Ana@Example.com>", f"<ana@example.com> {deep}".encode()))
    assert m.sender == EmailAddress("", "")


def _mbox_message(n: int, body: str, *headers: str) -> bytes:
    lines = [
        f"From ana@example.com Tue Mar  4 10:3{n}:00 2025",
        "From: Ana Ruiz <ana@example.com>",
        f"Date: Tue, 4 Mar 2025 10:3{n}:00 +0000",
        f"Message-ID: <m{n}@example.com>",
        "Subject: Launch plan",
        *headers,
        "",
        body,
        "",
    ]
    return "\n".join(lines).encode()


def test_an_mbox_file_is_its_messages_with_from_lines_unescaped() -> None:
    data = _mbox_message(0, "First.\n>From the top\n>>From deeper") + _mbox_message(
        1, "Second.", "In-Reply-To: <m0@example.com>"
    )
    first, second = parse_mbox(b"\n" + data)
    assert first.body_text == "First.\nFrom the top\n>From deeper\n"
    assert (second.message_id, second.in_reply_to) == ("m1@example.com", "m0@example.com")
    # The composer threads them as one conversation.
    [record] = thread_records([first, second], window_days=30, per_thread_max=1_000).records
    composed = compose_thread(record)
    assert len(composed.turns) == 2
    assert composed.text.endswith("wrote at 2025-03-04T10:31:00Z:\nSecond.")


def test_an_mbox_file_past_the_message_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_upload, "MAX_MBOX_MESSAGES", 2)
    data = b"".join(_mbox_message(n, f"Message {n}.") for n in range(3))
    with pytest.raises(MailUploadInvalid, match="more than 2 messages"):
        parse_mbox(data)
    assert len(parse_mbox(data[: data.index(b"From ana", 1 + data.index(b"From ana", 1))])) == 2


def test_an_mbox_file_names_the_message_it_cannot_read() -> None:
    with pytest.raises(MailUploadInvalid, match="starts with a `From ` line"):
        parse_mbox(b"Subject: no separator\n\nbody\n")
    broken = _mbox_message(0, "Fine.") + _mbox_message(1, "No date.").replace(
        b"Date: Tue, 4 Mar 2025 10:31:00 +0000\n", b""
    )
    with pytest.raises(MailUploadInvalid, match="^message 2: Date"):
        parse_mbox(broken)
