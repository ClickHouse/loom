"""What an org admin's op checks about its target and its caller, for the ops
that set an org-wide control (`org.set_model_calls`, `extraction_policy.set`), and how a
set answers once its write is committed."""

from __future__ import annotations

from collections.abc import Awaitable

from server.core import pg
from server.core.errors import AuthInsufficientError, LoomServerError, ValidationError
from server.core.listed_names import quoted_name


def one_org(org: str) -> None:
    """Refuse a value that names no org: "", "-" (the identity tuple's none),
    "*" (a wildcard) or one with surrounding space."""
    if org.strip() in ("", "-", "*") or org != org.strip():
        raise ValidationError(f"org must name one org, got {quoted_name(org)}")


def caller() -> tuple[str, bool]:
    """(the caller's subject, whether it is a platform admin). With auth off
    (development) there is no caller: "admin", and nothing to lock against."""
    from server.auth.context import current_auth
    from server.operations.base import Role

    auth = current_auth()
    if auth is None:
        return "admin", True
    return auth.subject or "admin", auth.has_role(Role.PLATFORM_ADMIN)


def own_authority(org: str) -> None:
    """Refuse a caller that may not change who is or becomes an org admin of `org`, or how
    the org's people sign in (`org.admin.*`, `org.sso.set|delete`, `org.issuers.set|delete`,
    `org.domain.add|verify|remove`, `org.scim.issue|revoke`): only a platform admin, or an
    org admin of `org` on a token its principal uses itself (`authz.org_reach`), may. A
    scoped, delegated or impersonated token, or a third-party client's session, keeps
    org_admin for the org's other ops, but through these it could make the org admins of
    its next sign-in. With auth off there is no caller to check."""
    from server.auth import authz
    from server.auth.context import current_auth
    from server.settings import settings

    auth = current_auth()
    if auth is None and not settings.auth_actually_required():
        return
    if auth is None or not (authz.is_platform_admin(auth) or authz.org_reach(auth, org)):
        raise AuthInsufficientError(
            f"changing who administers org {quoted_name(org)}, or how its people sign in, needs "
            "an org admin of it signed in itself, or a platform admin"
        )


async def answer_after_write[T](read: Awaitable[T]) -> T:
    """The answer of a set whose write is committed, which `read` builds from the stored
    rows. A read that answers 503 leaves the change in force with no answer and no audit
    row, so the call answers 503 POSTGRES_UNAVAILABLE with `outcome_unknown`, never as a
    call that wrote nothing."""
    try:
        return await read
    except LoomServerError as e:
        if e.status_code != 503:
            raise
        raise pg.PostgresUnavailableError(
            "the change is written; its answer could not be read", outcome_unknown=True
        ) from e
