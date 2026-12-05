"""The invitation email, sent over SMTP when `smtp_url`, `mail_from` and
`public_base_url` are set. A failed send is logged and reported as not sent: the
invitation stands, and whoever made it copies the link instead."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from urllib.parse import unquote, urlsplit

from server.settings import settings

log = logging.getLogger(__name__)


def can_send() -> bool:
    return bool(settings.smtp_url and settings.mail_from and settings.public_base_url)


def _message(
    to: str, *, inviter: str, namespace: str, role: str, url: str, expires_at: int
) -> EmailMessage:
    until = datetime.fromtimestamp(expires_at, UTC).strftime("%d %B %Y, %H:%M UTC")
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    msg["To"] = to
    msg["Subject"] = f"{inviter} invited you to {namespace} on Loom"
    msg.set_content(
        f"{inviter} invited you to the Loom namespace {namespace}, with the role {role}.\n\n"
        f"Open this link, sign in, and accept:\n{url}\n\n"
        f"The link works once, until {until}. If you did not expect it, ignore this email.\n"
    )
    return msg


def _send(msg: EmailMessage) -> None:
    u = urlsplit(settings.smtp_url)
    host = u.hostname or ""
    tls = ssl.create_default_context()
    client: smtplib.SMTP
    if u.scheme == "smtps":
        client = smtplib.SMTP_SSL(
            host, u.port or 465, context=tls, timeout=settings.smtp_timeout_seconds
        )
    elif u.scheme == "smtp":
        client = smtplib.SMTP(host, u.port or 587, timeout=settings.smtp_timeout_seconds)
    else:
        raise ValueError("smtp_url must start with smtp:// or smtps://")
    with client:
        if u.scheme == "smtp":
            client.ehlo()
            # The link admits whoever reads it, and a login's password goes with it: neither
            # is sent in the clear.
            if not client.has_extn("starttls"):
                raise smtplib.SMTPNotSupportedError("the server offers no STARTTLS")
            client.starttls(context=tls)
            client.ehlo()
        if u.username:
            client.login(unquote(u.username), unquote(u.password or ""))
        client.send_message(msg)


async def send_invite(
    to: str, *, inviter: str, namespace: str, role: str, url: str, expires_at: int
) -> bool:
    """Email the link to `to`; True when the mail server took it."""
    if not (to and can_send()):
        return False
    try:
        # Inside: the email library refuses a header with a line break in it.
        msg = _message(
            to, inviter=inviter, namespace=namespace, role=role, url=url, expires_at=expires_at
        )
        await asyncio.to_thread(_send, msg)
    except Exception as e:  # noqa: BLE001 — a failed email leaves the link to copy
        # Not the address: the audit row leaves it out, and no erasure reaches the log.
        log.warning("invite mail: not sent: %s", type(e).__name__)
        return False
    return True
