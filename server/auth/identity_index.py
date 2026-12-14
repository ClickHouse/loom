"""A cell's side of the router's email-to-org index (server/router/identity.py,
docs/architecture/cells.md, "Platform sign-in"): the posts that keep its rows following each
account's contact email, its active flag and its link state, and each grant stored under an
email, and the reads the shared host's platform sign-in makes.

Only a cell with a router writes the index (`on`); elsewhere nothing here posts or reads.
Every address is posted and compared as the router keys it (`hashing.index_email`).

Under `oidc_jit_org_mode=personal` an account writer posts `add` before its account write,
within CLAIM_TTL_S of it (`bounded`), so a failure between them leaves at most a row with
no account, which only misroutes a sign-in to an org that refuses it, never an account
with no row; a failed `add` fails its write (503). Under `fixed` nothing reads the index
for sign-in, so every post is best effort and runs on its own: the write never waits for
the router. A best-effort post (every post under `fixed`; a `remove` and a grant writer's
post, which follow a write already stored, under `personal` too) that fails is logged at
most once a minute, counted on `loom.identity_index.posts_skipped` and left to the daily
reconcile.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from server.core import cell_router, shielded
from server.core.hashing import index_email
from server.settings import settings

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

_skip_logged_at = -60.0


def on() -> bool:
    """Whether this process keeps the index: a cell with its router configured."""
    return bool(settings.cell) and not cell_router.unset()


def personal() -> bool:
    return settings.oidc_jit_org_mode == "personal"


async def _ask(
    what: str,
    path: str,
    body: dict[str, Any],
    org: str = "-",
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """The router's answer to identity route `path`; the caller's error otherwise, which
    the caller logs (`_skipped`, or its own line)."""
    from server.auth import tenancy

    path = f"/cells/v1/cells/{settings.cell}/identity/{path}"
    return await tenancy.ask_router(org, what, "POST", path, json=body, client=client, quiet=True)


def _skipped(what: str, e: Exception) -> None:
    from server.observability import metrics

    global _skip_logged_at
    metrics.record_identity_index_skip()
    if time.monotonic() - _skip_logged_at > 60:
        _skip_logged_at = time.monotonic()
        log.warning("identity index: %s not posted, left to the reconcile: %s", what, e)


async def _post(what: str, path: str, body: dict[str, Any], org: str) -> None:
    try:
        await _ask(what, path, body, org)
    except Exception as e:  # noqa: BLE001 — a best-effort post never fails its writer
        _skipped(what, e)


async def _best_effort(what: str, path: str, body: dict[str, Any], org: str) -> None:
    """Post, a failure skipped. Under `fixed` the post runs on its own, held to its end
    (`shielded.held`), so the write it follows never waits for the router."""
    if personal():
        await _post(what, path, body, org)
    else:
        shielded.held(_post(what, path, body, org), name="identity_index.post")


@asynccontextmanager
async def bounded() -> AsyncIterator[None]:
    """The bound an account writer runs its `add` and its account write within under
    `personal`: CLAIM_TTL_S for the whole block and its share for each ClickHouse
    statement, as an email claim bounds them, so a write that has not landed by then fails
    as a write does. The reconcile's grace (`identity.RECONCILE_GRACE_S`) is ten times it.
    Under `fixed`, whose posts the write never waits for, and off the index, no bound is
    added."""
    if not on() or not personal():
        yield
        return
    from server.auth.self_signup import CLAIM_TTL_S
    from server.core import leases
    from server.core.ch import statement_timeout

    async with asyncio.timeout(CLAIM_TTL_S):
        with statement_timeout(leases.statement_bound(CLAIM_TTL_S)):
            yield


async def account_added(email: str, org: str, *, role: str, verified: bool) -> None:
    """Before an account write that names `email` in `org`: its row, with `role` (`owner`
    for the org's first owner, else `member`) and `verified` (an SSO account, or a
    password account linked to the email). Under `personal` a failure raises, so the write
    is not made."""
    if not on() or not email:
        return
    row = {"email": index_email(email), "org": org, "role": role, "verified": verified}
    body = {"rows": [row]}
    if personal():
        await _ask("index add", "add", body, org)
    else:
        await _best_effort("index add", "add", body, org)


async def invited(email: str, org: str) -> None:
    """After a grant stored under `email`, which no account of `org` holds: its invited row
    (best effort; an add never lowers an account's row)."""
    if on():
        row = {"email": index_email(email), "org": org, "role": "invited", "verified": False}
        await _best_effort("index add", "add", {"rows": [row]}, org)


async def removed(email: str, org: str) -> None:
    """`email`'s row of `org` (best effort; the reconcile deletes what this misses)."""
    if on() and email:
        body = {"email": index_email(email), "org": org}
        await _best_effort("index remove", "remove", body, org)


async def named(org: str, email: str) -> bool:
    """Whether an active account of `org` names `email`, as the router keys an address
    (`hashing.index_email`), read past every write that landed."""
    from server.core.ch import get_client, own_write_reads

    with own_write_reads():
        row = await get_client().query_one(
            "SELECT 1 AS x FROM loom.namespaces FINAL WHERE org = {org:String} "
            "AND lowerUTF8(trimBoth(normalizeUTF8NFKC(contact_email))) = {email:String} "
            "AND active = 1 LIMIT 1",
            params={"org": org, "email": index_email(email)},
        )
    return row is not None


async def keeps_personal_owner(email: str, org: str) -> bool:
    """Whether `email`'s row of `org` is the owner row of a personal org. That row is the
    only route back to the org: dropping it makes the next sign-in mint another org and
    leaves the first one unreachable. A check the router does not answer keeps the row;
    the reconcile drops a member row this leaves."""
    if not personal() or not email:
        return False
    try:
        return await owner_admitted(email, org)
    except Exception as e:  # noqa: BLE001 — deleting the row could orphan the org
        _skipped("index remove", e)
        return True


async def account_gone(email: str, org: str) -> None:
    """After an account write that took `email` off an active account of `org` (a release,
    a delete, a relink): its row goes unless another active account still names it, or it
    is the owner row of a personal org."""
    if not on() or not email:
        return
    try:
        still = await named(org, email)
    except Exception as e:  # noqa: BLE001 — the account write stands; the reconcile repairs
        _skipped("index remove", e)
        return
    if not still and not await keeps_personal_owner(email, org):
        await removed(email, org)


async def email_is_verified(row: dict[str, Any]) -> bool:
    """Whether an account row is verified for the index: it has no password, or the
    password account is linked to its email. A password account that is also linked is
    still a password account; treating it as unverified makes the next platform sign-in
    skip the org."""
    if not row.get("password_hash"):
        return True
    email = str(row.get("contact_email") or "")
    org, namespace = str(row.get("org") or ""), str(row.get("namespace") or "")
    if not email or not org or not namespace:
        return False
    from server.auth.sso_links import linked

    return (org, namespace) in await linked(email)


async def unlinked(email: str, org: str) -> None:
    """After an unlink in `org`: the row goes, and comes back unverified while an active
    account still names the email (an add never lowers)."""
    if not on():
        return
    await removed(email, org)
    try:
        still = await named(org, email)
    except Exception as e:  # noqa: BLE001 — the unlink stands; the reconcile repairs
        _skipped("index add", e)
        return
    if still:
        row = {"email": index_email(email), "org": org, "role": "member", "verified": False}
        await _best_effort("index add", "add", {"rows": [row]}, org)


async def lookup(email: str) -> list[dict[str, Any]]:
    """The active orgs `email` reaches, from the router (the first cell's read)."""
    answer = await _ask("index lookup", "lookup", {"email": email})
    return list(answer.get("orgs") or [])


async def personal_org(email: str) -> dict[str, Any]:
    """`email`'s personal org's directory row, made on first ask."""
    return await _ask("personal org", "personal_org", {"email": email})


async def owner_admitted(email: str, org: str) -> bool:
    """Whether `email` holds the owner row of `org`, a personal org."""
    answer = await _ask("index check", "check", {"email": email, "org": org}, org)
    return answer.get("admission") == "owner"


# A reconcile's calls, through the one client its pass keeps (`tenancy.router_client`).


async def add_page(
    rows: list[dict[str, Any]], t0: str, org: str, client: httpx.AsyncClient | None = None
) -> None:
    """A reconcile page: `rows` written as sent where last seen before `t0`."""
    await _ask("index reconcile", "add", {"rows": rows, "t0": t0}, org, client)


async def reconcile_begin(org: str, client: httpx.AsyncClient | None = None) -> str:
    answer = await _ask("index reconcile", "reconcile_begin", {"org": org}, org, client)
    return str(answer["t0"])


async def reconcile_finish(
    org: str, t0: str, *, keep_owner: bool, client: httpx.AsyncClient | None = None
) -> int:
    body = {"org": org, "t0": t0, "keep_owner": keep_owner}
    return int((await _ask("index reconcile", "reconcile_finish", body, org, client))["removed"])
