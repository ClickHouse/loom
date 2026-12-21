"""The namespaces a read covers: its own and the ones it names, each checked as a read."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from server.auth import authz
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core.errors import AuthInsufficientError, IdentityIncompleteError, ValidationError
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo


async def readable_namespaces(org: str, namespace: str, names: list[str]) -> list[str]:
    """`namespace` (the transport gated it) and `names`, each gated as a read of
    its own (`@me` is the end user's personal collection): AuthInsufficientError
    for the first the caller may not read."""
    read, _ = await _gated(org, namespace, names, strict=True)
    return [namespace, *(ns for ns in read if ns != namespace)]


async def readable_subset(org: str, namespace: str, names: list[str]) -> list[str]:
    """`namespace` (the transport gated it) and the `names` the caller may read, each
    gated as a read of its own (`@me` is the end user's personal collection). A name the
    caller may not read, or whose check could not run, is left out, never refused, so one
    stale name does not fail a read of the others."""
    read, _ = await _gated(org, namespace, names, strict=False)
    return [namespace, *(ns for ns in read if ns != namespace)]


async def readable_named(org: str, namespace: str, names: list[str]) -> tuple[list[str], int]:
    """The names of `names` the caller may read, each gated as a read of its own, in the
    caller's order and once each (`@me` resolved), and how many distinct others there
    were. `namespace` (the transport gated it) is read only when `names` lists it. A name
    whose check fails, cannot run or cannot resolve counts as unread, so a name that does
    not exist and one the caller may not read count alike; none raises."""
    return await _gated(org, namespace, names, strict=False)


async def _gated(
    org: str, namespace: str, names: list[str], *, strict: bool
) -> tuple[list[str], int]:
    """Each of `names` once, in order, gated as a read, `namespace` passing unchecked,
    and how many distinct names were left out. `strict` checks them one at a time and
    raises for the first one the caller may not read; otherwise the checks run together
    and a name refused, unverifiable or unresolvable is left out and counted."""
    auth = current_auth()
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        try:
            resolved = personal_namespace(auth, org, name)
        except ValueError as e:
            if strict:
                raise ValidationError(str(e)) from e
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
        reads = await asyncio.gather(*(_reads(auth, org, ns) for ns in others))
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
