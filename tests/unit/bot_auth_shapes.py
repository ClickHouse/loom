"""The token shapes of a call a bot is behind, for tests of what keys on the bot
(`server.auth.agents.bot_of`): its own service-account token, an agent's token under it, a
trusted caller acting for a person on its behalf, and a delegation token that reads as the
person. `person` is the person's own token, which no bot is behind, and `service_token` a
service account's of any subject, which reads for no person."""

from __future__ import annotations

from server.auth.jwt import AuthInfo
from server.operations.base import Role

ORG = "acme"


def _token(subject: str, *, service_account: bool, **fields: str) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=service_account,
        **fields,
    )


def auth_shapes(bot: str) -> dict[str, AuthInfo]:
    """Each shape of a call `bot` is behind, by name."""
    return {
        "own": _token(f"sa:{bot}", service_account=True),
        "agent": _token(f"sa:{bot}:agent-x", service_account=True),
        "acting_for": _token("u1@example.com", service_account=False, impersonated_by=f"sa:{bot}"),
        # A delegation token reads as the person who consented, its creator.
        "delegation": _token(
            "u1@example.com",
            service_account=False,
            act=f"sa:{bot}",
            creator="u1@example.com",
            delegation_id="d-1",
        ),
    }


def person(subject: str = "u1@example.com", **fields: str) -> AuthInfo:
    """A person's own token: no bot is behind it."""
    return _token(subject, service_account=False, **fields)


def service_token(subject: str, **fields: str) -> AuthInfo:
    """A service account's token of `subject`: it reads for no person."""
    return _token(subject, service_account=True, **fields)
