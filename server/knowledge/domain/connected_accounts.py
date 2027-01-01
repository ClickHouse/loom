"""Caller-owned provider registrations, without credentials in their representation."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime

KINDS = frozenset({"gdrive", "notion", "linear"})
CREDENTIAL_PURPOSE = "connected_accounts.credential"
EMAIL_PURPOSE = "connected_accounts.email"
PKCE_PURPOSE = "connected_accounts.pkce"

# The `error` codes an authorization response carries: RFC 6749 section 4.1.2.1, and the
# OpenID Connect Core 1.0 section 3.1.2.6 entries of the OAuth Extensions Error Registry.
CONSENT_ERRORS = frozenset(
    {
        "invalid_request",
        "unauthorized_client",
        "access_denied",
        "unsupported_response_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "interaction_required",
        "login_required",
        "account_selection_required",
        "consent_required",
        "invalid_request_uri",
        "invalid_request_object",
        "request_not_supported",
        "request_uri_not_supported",
        "registration_not_supported",
    }
)
# The code reported for a provider's `error` outside `CONSENT_ERRORS`.
OTHER_CONSENT_ERROR = "other"
# Not a setting: a wire bound of a refusal's text, in characters.
REFUSAL_DESCRIPTION_MAX = 200
_CUT = "…"


@dataclass(frozen=True)
class ProviderRefusal:
    """Why a provider refused a consent, as a person may read it: a registry code and the
    provider's description as bounded plain text, '' when it gave none or none is kept."""

    error: str
    description: str = ""


def _plain(text: str) -> str:
    """`text` on one line: each control, format (bidirectional overrides among them),
    surrogate, private-use, unassigned or separator character a space, runs of spaces one."""
    return " ".join("".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text).split())


def provider_refusal(error: str, description: str, *, withheld: Iterable[str]) -> ProviderRefusal:
    """The refusal a provider's redirect names with `error` and `error_description`.
    `error` is kept only as a registry code (`OTHER_CONSENT_ERROR` otherwise). The
    description is plain text on one line, cut to `REFUSAL_DESCRIPTION_MAX` characters,
    and dropped when it holds any of `withheld` (the callback's state, code and browser
    binding): a provider's text never carries them on. An `error_uri` is never kept."""
    code = error if error in CONSENT_ERRORS else OTHER_CONSENT_ERROR
    shown = _plain(description)
    if len(shown) > REFUSAL_DESCRIPTION_MAX:
        shown = shown[: REFUSAL_DESCRIPTION_MAX - 1].rstrip() + _CUT
    if any(secret and (secret in description or secret in shown) for secret in withheld):
        shown = ""
    return ProviderRefusal(code, shown)


@dataclass(frozen=True, repr=False)
class ConnectedAccount:
    org: str
    subject: str
    kind: str
    # A connection's identity survives refresh but changes on replacement or stop.
    connection_id: str
    account_id: str = ""
    workspace_id: str = ""
    account_email_enc: str = field(default="", repr=False)
    credential_enc: str = field(default="", repr=False)
    scopes: tuple[str, ...] = ()
    active: bool = False
    # An outstanding rotation fences another presenter without holding a lease over HTTP.
    refresh_id: str = ""
    connected_at: datetime | None = None
    disconnected_at: datetime | None = None
    version: int = 0

    def __repr__(self) -> str:
        return "ConnectedAccount(<redacted>)"


def source_matches(
    account: ConnectedAccount, *, org: str, owner: str, kind: str, connection_id: str
) -> bool:
    """An exact active registration, never an email or an audit attribution."""
    return bool(
        connection_id
        and org
        and owner
        and kind in KINDS
        and account.active
        and account.credential_enc
        and account.org == org
        and account.subject == owner
        and account.kind == kind
        and account.connection_id == connection_id
    )


def accepts_callback(account: ConnectedAccount | None, expected_connection: str) -> bool:
    """A stop of even an absent account invalidates a previously started callback."""
    return (account.connection_id if account is not None else "") == expected_connection


def stopped(account: ConnectedAccount, *, connection_id: str, at: datetime) -> ConnectedAccount:
    if not connection_id or connection_id == account.connection_id:
        raise ValueError("connection_identity_required")
    return replace(
        account,
        active=False,
        connection_id=connection_id,
        credential_enc="",
        account_email_enc="",
        account_id="",
        workspace_id="",
        scopes=(),
        refresh_id="",
        disconnected_at=at,
    )


def refreshing(account: ConnectedAccount, *, refresh_id: str) -> ConnectedAccount:
    if (
        not account.active
        or not account.credential_enc
        or not account.connection_id
        or account.refresh_id
        or not refresh_id
    ):
        raise ValueError("connection_unavailable")
    return replace(account, refresh_id=refresh_id)


def rotated(
    account: ConnectedAccount, *, expected_connection: str, refresh_id: str, credential_enc: str
) -> ConnectedAccount:
    if (
        not account.active
        or not account.credential_enc
        or not expected_connection
        or account.connection_id != expected_connection
        or not refresh_id
        or account.refresh_id != refresh_id
        or not credential_enc
    ):
        raise ValueError("connection_changed")
    return replace(account, credential_enc=credential_enc, refresh_id="")
