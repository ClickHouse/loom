"""Delegation tokens for unit tests, minted with the claims the exchange mints
(`consent.token_claims`).

    token = delegation_token(ns_roles={"support": "admin"})

The token reads as `subject` for the bot `BOT` under the consent `CONSENT`, so a test
states only what its case is about. Any other `mint_token` keyword passes through and
replaces its default; `None` leaves the claim out.
"""

from __future__ import annotations

import time
from typing import Any

from server.auth.consent import token_claims
from server.auth.jwt import mint_token

BOT = "sa:helpdesk"
CONSENT = "e" * 32


def delegation_token(
    subject: str = "ada",
    org: str = "acme",
    *,
    ns_roles: dict[str, str] | None = None,
    **over: Any,
) -> str:
    """A delegation token reading as `subject` in `org` with `ns_roles` (viewer on
    `support` by default), for `BOT` under `CONSENT`."""
    ns_roles = ns_roles or {"support": "viewer"}
    claims = token_claims(subject, BOT, CONSENT, ns_roles, since=int(time.time()), ttl=300)
    return mint_token(subject, org, list(ns_roles), [], **(claims | over))
