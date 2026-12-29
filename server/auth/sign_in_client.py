"""Which sign-in minted a person's token: the dashboard's, or any other.

The dashboard's sign-in sessions mint their access tokens in one place
(`oauth.session_access_token`): the identity provider's sign-in
(`oauth._dashboard_signed_in`), the password sign-in (`POST /v1/auth/login`) and each
refresh of a password sign-in's session, whose OAuth client is `CLIENT_ID`. Self sign-up
mints the dashboard's other token. Each writes the claim `cl` with the one value
`dashboard`, and no other mint writes it: a CLI login, a service token, an agent's token
and every token minted from another token carry none. A token without it is no dashboard
session, so a token an earlier server minted reads as none until the person signs in again.
The authorization page (`delegation_page._person`) mints no token and binds its person's
claims under the same value while it answers.

The claim says how a token was minted, not which program holds it: a program given a
dashboard token, or a person's password to mint one, reads as that person's dashboard.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

CLAIM: Final = "cl"
DASHBOARD: Final = "dashboard"
# The OAuth client a password sign-in's session refreshes and signs out as
# (`/oauth/token`, `/oauth/revoke`), the id the dashboard names.
CLIENT_ID: Final = "loom-dashboard"


def is_dashboard_session(auth: AuthInfo | None) -> bool:
    """Whether `auth` carries the dashboard sign-in's mark and acts for no one else."""
    return auth is not None and auth.sign_in_client == DASHBOARD and not auth.impersonated_by
