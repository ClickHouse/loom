"""The namespaces a read covers: its own and the ones it names, each checked as a read."""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.auth import authz
from server.auth.context import current_auth
from server.auth.fail_closed import gather_noted, keeping_unverified
from server.auth.gateway import personal_namespace
from server.core.errors import AuthInsufficientError, IdentityIncompleteError, ValidationError
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

# The read checks one lenient read (`readable_subset`, `readable_named`) runs at once: a
# read names up to 100 namespaces.
# not a setting: one request's fan-out; the ClickHouse and Postgres pools bound the total
_CHECKS_AT_ONCE = 8


async def readable_namespaces(org: str, namespace: str, names: list[str]) -> list[str]:
    """`namespace` (the transport gated it) and `names`, each gated as a read of
    its own (`@me` is the end user's personal collection): AuthInsufficientError
    for the first the caller may not read."""
    read, _ = await _gated(org, namespace, names, strict=True)
    return [namespace, *(ns for ns in read if ns != namespace)]


async def readable_subset(
    org: str, namespace: str, names: list[str], *, auth: AuthInfo | None = None
) -> list[str]:
    """`namespace` (the transport gated it) and the `names` the caller may read, each
    gated as a read of its own (`@me` is the end user's personal collection). A name the
    caller may not read, or whose check could not run, is left out, never refused, so one
    stale name does not fail a read of the others. `auth`: the credential gated, the
    request's when None."""
    read, _ = await _gated(org, namespace, names, strict=False, auth=auth)
    return [namespace, *(ns for ns in read if ns != namespace)]


async def readable_named(org: str, namespace: str, names: list[str]) -> tuple[list[str], int]:
    """The names of `names` the caller may read, each gated as a read of its own, in the
    caller's order and once each (`@me` resolved), and how many distinct others there
    were. `namespace` (the transport gated it) is read only when `names` lists it. A name
    whose check fails, cannot run or cannot resolve counts as unread, so a name that does
    not exist and one the caller may not read count alike; none raises."""
    return await _gated(org, namespace, names, strict=False)


def resolve_alias(
    auth: AuthInfo | None, org: str, name: str, *, otherwise: str | None = None
) -> str:
    """`name`, with `@me` read as the end user's personal collection. For a caller with
    none, `otherwise` in its place, or ValidationError when `otherwise` is None: a strict
    read refuses the alias, a lenient one leaves it out ('') and an answer set keeps it to
    count it as left out."""
    try:
        return personal_namespace(auth, org, name)
    except ValueError as e:
        if otherwise is None:
            raise ValidationError(str(e)) from e
        return otherwise


async def _gated(
    org: str,
    namespace: str,
    names: list[str],
    *,
    strict: bool,
    auth: AuthInfo | None = None,
) -> tuple[list[str], int]:
    """Each of `names` once, in order, gated as a read for `auth` (the request's when
    None), `namespace` passing unchecked, and how many distinct names were left out.
    `strict` checks them one at a time and raises for the first one the caller may not
    read; otherwise at most `_CHECKS_AT_ONCE` checks run at once, a failed read any of
    them notes is noted for the request (`gather_noted`), and a name refused,
    unverifiable or unresolvable is left out and counted. Every name is one the read
    names or covers, so a check that could not verify marks the answer the server's
    through the private work a request with a mirror runs its page reads in
    (`fail_closed.keeping_unverified`)."""
    auth = auth if auth is not None else current_auth()
    out: list[str] = []
    seen: set[str] = set()
    with keeping_unverified():
        for name in names:
            resolved = resolve_alias(auth, org, name, otherwise=None if strict else "")
            if not strict and not resolved:
                seen.add(name)  # the alias no namespace answers to, counted once
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            if strict and resolved != namespace:
                try:
                    await authz.check_authorized(auth, Role.VIEWER, org=org, namespace=resolved)
                except PermissionError as e:  # refused, or unverifiable (`e.unverified`)
                    raise AuthInsufficientError(str(e)) from e
            out.append(resolved)
        if not strict:
            others = [ns for ns in out if ns != namespace]
            reads = await gather_noted(_CHECKS_AT_ONCE, (_reads(auth, org, ns) for ns in others))
            refused = {ns for ns, read in zip(others, reads, strict=True) if not read}
            out = [ns for ns in out if ns not in refused]
    return out, len(seen) - len(out)


async def _reads(auth: AuthInfo | None, org: str, namespace: str) -> bool:
    """Whether the caller may read `namespace`: False for a refusal, a check that could
    not be verified and an identity the check finds incomplete."""
    try:
        await authz.check_authorized(auth, Role.VIEWER, org=org, namespace=namespace)
    except (PermissionError, IdentityIncompleteError):
        return False
    return True
