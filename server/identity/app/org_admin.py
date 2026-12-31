"""What an org admin's op checks about its target and its caller, for the ops
that set an org-wide control (`org.set_model_calls`, `extraction_policy.set`), and how a
set answers once its write is committed."""

from __future__ import annotations

from collections.abc import Awaitable

from server.core.errors import AuthInsufficientError, LoomServerError, ValidationError
from server.core.listed_names import quoted_name


def one_org(org: str) -> None:
    """Refuse a value that names no org: "", "-" (the identity tuple's none),
    "*" (a wildcard) or one with surrounding space."""
    if org.strip() in ("", "-", "*") or org != org.strip():
        raise ValidationError(f"org must name one org, got {quoted_name(org)}")


def caller(org: str) -> str:
    """Who the caller is in `org`, as a row it writes there names it (`subject_in`): the
    setting's `updated_by`. With auth off (development) there is no caller: "admin"."""
    from server.auth.context import current_auth
    from server.core.principals import subject_in

    auth = current_auth()
    if auth is None:
        return "admin"
    return subject_in(auth, org) or "admin"


def own_authority(org: str) -> None:
    """Refuse a caller that may not change who is or becomes an org admin of `org`, who
    belongs to it or how its people sign in (`org.admin.*`, `org.sso.set|delete`,
    `org.issuers.set|delete`, `org.domain.add|verify|remove`, `org.scim.issue|revoke`,
    `person.remove`): only an org admin of `org` on a token its principal uses itself
    (`authz.org_reach`) may. A scoped, delegated or impersonated token, or a third-party
    client's session, keeps org_admin for the org's other ops, but through these it could
    make the org admins of its next sign-in. A platform admin passes no step of these ops:
    in an open org it makes an account org admin with `org.update` (`add_org_admin`), which
    then signs in. With auth off there is no caller to check."""
    from server.auth import authz
    from server.auth.context import current_auth
    from server.settings import settings

    auth = current_auth()
    if auth is None and not settings.auth_actually_required():
        return
    if auth is None or not authz.org_reach(auth, org):
        raise AuthInsufficientError(
            f"changing who administers org {quoted_name(org)}, who belongs to it or how "
            "its people sign in needs an org admin of it signed in itself"
        )


async def answer_after_write[T](read: Awaitable[T]) -> T:
    """The answer of a set whose write is committed, which `read` builds from the stored
    rows. A read that answers 503 leaves the change in force with no answer and no audit
    row, so its 503 is answered with `outcome_unknown`, never as a call that wrote
    nothing."""
    try:
        return await read
    except LoomServerError as e:
        if e.status_code == 503:
            e.extra["outcome_unknown"] = True
        raise
