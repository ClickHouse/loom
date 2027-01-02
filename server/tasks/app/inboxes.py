"""``inbox.*``: registering an inbox, listing inboxes and the principals
that may post, and the owner's policy rows."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from server.auth import authz
from server.auth.context import current_auth
from server.auth.directory import repositories_read_once
from server.code.domain.index.repos import derived_once
from server.core import request_work
from server.core.datetimes import utc_now as _now
from server.operations.base import Role
from server.tasks.api.models_task import (
    InboxListInput,
    InboxListOutput,
    InboxPolicyListInput,
    InboxPolicyListOutput,
    InboxPolicySetInput,
    InboxPolicySetOutput,
    InboxPrincipalsInput,
    InboxPrincipalsOutput,
    InboxRegisterInput,
    InboxRegisterOutput,
    Principal,
)
from server.tasks.app.common import (
    _actor,
    _caller_subject,
    _conflict,
    _in_scope,
    _inbox_payload,
    _invalid,
    _load_readable_inbox,
    _loads,
    _naive,
    _policy_payload,
    _require_admin_side,
)
from server.tasks.domain.questions import (
    QUESTION_INBOX_PREFIX,
    default_inbox,
    reserved_for_questions,
)
from server.tasks.store import repo as repo
from server.tasks.store.rows import GrantSubjectRow, InboxRow, PolicyRow, ServiceAccountRow

# How far back the poster picker reads the ledger for who called in the namespaces it
# names that the caller reads, and when: a month is one or two of its monthly partitions.
# not a setting: the wire contract of `inbox.principals` (its `last_seen` field says 30 days)
LAST_SEEN_LOOKBACK_DAYS = 30

# The gate checks `_admitted` makes before it yields the event loop: a check costs some
# tens of microseconds of CPU and issues no statement, so an org of thousands of
# namespaces would otherwise hold the loop for the whole of them.
# not a setting: it bounds how long the event loop is held, never what is answered.
_CHECKS_AT_ONCE = 200


async def fetch_inbox(org: str, inbox: str) -> dict[str, Any] | None:
    """The live inbox row as a plain dict, or None when it is not registered —
    the read another domain makes before it posts to an inbox."""
    return await repo.fetch_inbox(org, inbox)


def next_version() -> int:
    """The tasks plane's version stamp: microseconds since the epoch, strictly
    increasing inside one process. A domain writing rows that sit beside the
    tasks plane's (a coverage watch and the task it posts) stamps them here so
    the two order the same way."""
    return repo.next_version()


async def server_version() -> int:
    """A task event's ``seq`` from the server's clock, as every task event is
    stamped, so the task cursors order a domain's event across replicas."""
    return await repo.server_version()


async def handle_inbox_register(input: InboxRegisterInput) -> InboxRegisterOutput:
    """Admin side: ``namespace`` is the owner namespace. Re-registering an
    existing inbox writes a new version (a settings edit); ``if_match_version``
    guards a racing edit. A name starting with ``questions-`` that the namespace
    does not hold registers only as the namespace's own question inbox.

    Inbox names are unique in the org, so a name another namespace holds is a
    conflict that names the owner only to a caller who may read it."""

    existing = await repo.fetch_inbox_row(input.org, input.inbox)
    held_here = existing is not None and existing["owner_namespace"] == input.namespace
    # Before the owner check, so a registered and a free question inbox name answer alike.
    if not held_here and reserved_for_questions(input.inbox, input.namespace):
        raise _invalid(
            f"inbox {input.inbox!r}: a name starting with {QUESTION_INBOX_PREFIX!r} is a "
            "namespace's question inbox; this namespace's is "
            f"{default_inbox(input.namespace)!r}",
            field="inbox",
        )
    if existing is not None and not held_here:
        owner = existing["owner_namespace"]
        readable = await _in_scope(input.org, owner, write=False, hides_answer=False)
        where = f"namespace {owner!r}" if readable else "another namespace"
        raise _conflict("INBOX_OWNED_ELSEWHERE", f"inbox {input.inbox!r} is owned by {where}")
    if (
        existing is not None
        and input.if_match_version is not None
        and int(existing["version"]) != input.if_match_version
    ):
        raise _conflict(
            "PRECONDITION_FAILED",
            "inbox changed since it was read",
            current_version=int(existing["version"]),
        )
    now = _naive(_now())
    row: InboxRow = {
        "org": input.org,
        "inbox": input.inbox,
        "owner_agent": input.owner_agent,
        "owner_namespace": input.namespace,
        "description": input.description,
        "posters": sorted(set(input.posters)),
        "accept_disclosure": sorted(set(input.accept_disclosure)),
        "default_lease_seconds": input.default_lease_seconds,
        "max_attempts": input.max_attempts,
        "max_defers": input.max_defers,
        "triage_escalate_after_seconds": input.triage_escalate_after_seconds,
        "webhook_url": input.webhook_url,
        "webhook_secret_ref": input.webhook_secret_ref,
        "created_by": (existing["created_by"] if existing else "")
        or _actor(f"process:{input.agent}"),
        "created_at": (existing["created_at"] if existing else None) or now,
        "updated_at": now,
        "version": repo.next_version(),
        "is_deleted": 0,
    }
    await repo.insert_inbox_version(row)
    repo.forget_inbox_row(input.org, input.inbox)
    return InboxRegisterOutput(inbox=_inbox_payload(row), created=existing is None)


async def handle_inbox_list(input: InboxListInput) -> InboxListOutput:
    if input.mine_everywhere:
        rows = await _postable_inboxes(input)
    else:
        rows = await repo.list_inboxes(input.org, namespace=input.namespace, limit=input.limit)
    return InboxListOutput(inboxes=[_inbox_payload(r) for r in rows])


async def _postable_inboxes(input: InboxListInput) -> list[InboxRow]:
    """The first `limit` inboxes of the org by name that `namespace` owns or the caller may
    post to, bound in the statement before its limit: an owner namespace the gate admits
    the caller to at writer, each asked once, or a posters list that names the caller's
    subject, or its agent label with no subject to check (`trust._poster_may_post`). Every
    inbox with auth off. A refusal never marks the answer unverified."""
    auth = current_auth()
    if auth is None:
        return await repo.list_inboxes(input.org, limit=input.limit)
    gate = authz.CachedGate(auth, input.org, hides_answer=False)
    owners = await repo.inbox_owner_namespaces(input.org)
    writable, platform = await _admitted(gate, owners, Role.WRITER)
    subject = _caller_subject(input.org)
    rows = await repo.list_inboxes(
        input.org,
        owners=sorted(writable | {input.namespace}),
        poster=subject or ("" if input.agent == "-" else input.agent),
        limit=input.limit,
    )
    _note_platform_access(platform, (r["owner_namespace"] for r in rows))
    return rows


async def _admitted(
    gate: authz.CachedGate, names: Iterable[str], role: Role
) -> tuple[set[str], set[tuple[str, str]]]:
    """Those of `names` the gate admits at `role`, each asked once, and the (org,
    namespace) pairs a platform grant admitted the caller on, held off the call
    (`request_work.platform_access_held`) for the caller to note those its answer shows
    (`_note_platform_access`). The gate takes grants from the cached maps, and the
    repository registry and the configured code entries are read once for them all, so the
    number of names adds no statement; the loop yields every `_CHECKS_AT_ONCE` checks."""
    ordered = sorted(set(names))
    admitted: set[str] = set()
    with (
        repositories_read_once(ordered),
        derived_once(),
        request_work.platform_access_held() as platform,
    ):
        for at, namespace in enumerate(ordered):
            if at and at % _CHECKS_AT_ONCE == 0:
                await asyncio.sleep(0)
            if await gate.admits(namespace, role):
                admitted.add(namespace)
    return admitted, platform


def _note_platform_access(platform: set[tuple[str, str]], shown: Iterable[str]) -> None:
    """Keep for the call the `namespace.platform_access` row of each namespace the answer
    shows that a platform grant admitted the caller on (`platform`, from `_admitted`): one
    per namespace shown, not one per namespace the checks admitted."""
    names = set(shown)
    for org, namespace in sorted(platform):
        if namespace in names:
            request_work.note_platform_access(org, namespace)


def _principal_kind(subject: str) -> str:
    if not subject or subject == "*":
        return "other"
    if subject.startswith("sa:"):
        return "service_account"
    return "human"


def _claimed(sa: ServiceAccountRow) -> dict[str, set[str]]:
    """Each name a service account's claim holds, with its roles there: its per-namespace
    map where it has one (its `roles` are then that map's values), else its `roles` on each
    of its `namespaces`. `*` reads through its creator's grants and names no namespace."""
    ns_roles = _loads(sa.get("ns_roles"), {})
    flat = set() if ns_roles else {str(r) for r in sa.get("roles") or []}
    claimed = {str(ns): set(flat) for ns in sa.get("namespaces") or []}
    for ns, role in ns_roles.items():
        claimed.setdefault(str(ns), set()).add(str(role))
    return claimed


async def _readable_named(
    org: str, owner_ns: str, accounts: list[ServiceAccountRow], grants: list[GrantSubjectRow]
) -> tuple[set[str], set[tuple[str, str]]]:
    """The namespaces the org's grants and service accounts' claims name, and `owner_ns`,
    that the caller may read, with the platform grants' admissions among them held
    (`_admitted`); every one, and none held, with auth off. One whose reach cannot be read
    is left out, and `degraded` carries `identity: principals_unverified`, which names no
    namespace."""
    named = {owner_ns, *(str(g["namespace"]) for g in grants)}
    for sa in accounts:
        named.update(_claimed(sa))
    named.discard("*")
    auth = current_auth()
    if auth is None:
        return named, set()
    gate = authz.CachedGate(auth, org, unverified="principals_unverified")
    return await _admitted(gate, named, Role.VIEWER)


def _principal_book(
    accounts: list[ServiceAccountRow],
    grants: list[GrantSubjectRow],
    readable: set[str],
    seen: dict[str, datetime],
    *,
    owner_ns: str,
    listed: set[str],
) -> dict[str, dict[str, Any]]:
    """The principals the caller is shown, by subject: each holder of a grant on a
    `readable` namespace, each of the inbox's `listed` posters, each subject `seen` calling
    in one, and each service account whose claim names one or is `*` under a creator such a
    grant shows. What each holds is kept to those namespaces, `last_seen` is its newest call
    `seen` there, and `can_already_post` is a writer or admin role on `owner_ns`."""
    book: dict[str, dict[str, Any]] = {}

    def entry(subject: str) -> dict[str, Any]:
        return book.setdefault(
            subject,
            {
                "subject": subject,
                "label": subject,
                "kind": _principal_kind(subject),
                "namespaces": set(),
                "roles": set(),
                "last_seen": None,
                "can_already_post": False,
            },
        )

    for g in grants:
        if g["namespace"] not in readable:
            continue
        e = entry(str(g["subject"]))
        e["namespaces"].add(str(g["namespace"]))
        e["roles"].add(str(g["role"]))
        if g["namespace"] == owner_ns and g["role"] in ("writer", "admin"):
            e["can_already_post"] = True
    # Lowercased, as the gate reads a subject's grants; a creator whose grant is under
    # another spelling of the same person leaves the bot out.
    granted = {subject.lower() for subject in book}
    for subject in listed:  # a listed poster the directory has forgotten still shows
        entry(subject)
    for subject in seen:  # a person who reaches a namespace through a group holds no grant
        entry(subject)
    for sa in accounts:
        subject = str(sa.get("sa_subject") or "")
        creator = str(sa.get("created_by") or "").lower()
        shown = {
            ns: roles
            for ns, roles in _claimed(sa).items()
            if ns in readable or (ns == "*" and creator in granted)
        }
        if not subject or not (shown or subject in book):
            continue
        e = entry(subject)
        e["label"] = str(sa.get("name") or subject)
        e["kind"] = "service_account"
        for ns, roles in shown.items():
            e["namespaces"].add(ns)
            e["roles"].update(roles)
        if shown.get(owner_ns, set()) & {"writer", "admin"}:
            e["can_already_post"] = True
    for subject, e in book.items():
        e["last_seen"] = seen.get(subject)
    return book


async def handle_inbox_principals(input: InboxPrincipalsInput) -> InboxPrincipalsOutput:
    """Admin side. The poster picker's source: the identities on the namespaces a grant, a
    service account's claim or the inbox names that the caller reads — grant holders
    (people under their login email, bots under ``sa:`` subjects), service accounts and the
    subjects the ledger saw calling there — and the inbox's listed posters, with what they
    hold there and when they last called there. Nobody is typed in by hand. Any person
    administers a namespace of their own, so a namespace the caller cannot read, a
    principal known only through one and a call made in one are never named. A platform
    grant's admission is kept for the namespaces the answer names alone."""

    # An inbox being registered has no row yet: the picker then reads the
    # directory against the caller's own namespace (the transport already
    # authorized the caller as its admin) with nothing listed. An inbox whose owner
    # namespace the caller cannot read answers the same way, so the name confirms nothing.
    inbox = await repo.fetch_inbox_row(input.org, input.inbox)
    if inbox is not None and not await _in_scope(input.org, inbox["owner_namespace"], write=False):
        inbox = None
    if inbox is None:
        owner_ns = input.namespace
        listed: set[str] = set()
    else:
        owner_ns = inbox["owner_namespace"]
        listed = set(inbox.get("posters") or [])
    await _require_admin_side(input.org, owner_ns)

    accounts = await repo.list_service_accounts(input.org)
    grants = await repo.list_grant_subjects(input.org)
    readable, platform = await _readable_named(input.org, owner_ns, accounts, grants)
    seen = await repo.subjects_seen(
        input.org, sorted(readable), lookback_days=LAST_SEEN_LOOKBACK_DAYS
    )
    book = _principal_book(accounts, grants, readable, seen, owner_ns=owner_ns, listed=listed)

    q = input.query.strip().lower()
    rows = [
        e for e in book.values() if not q or q in e["subject"].lower() or q in e["label"].lower()
    ]
    order = {"human": 0, "service_account": 1, "other": 2}
    rows.sort(key=lambda e: (order[e["kind"]], e["label"].lower(), e["subject"]))
    truncated = len(rows) > input.limit
    out = [
        Principal(
            subject=e["subject"],
            label=e["label"],
            kind=e["kind"],
            namespaces=sorted(e["namespaces"]),
            roles=sorted(e["roles"]),
            last_seen=e["last_seen"],
            can_already_post=e["can_already_post"],
            listed=e["subject"] in listed,
        )
        for e in rows[: input.limit]
    ]
    _note_platform_access(platform, {owner_ns, *(ns for p in out for ns in p.namespaces)})
    return InboxPrincipalsOutput(principals=out, truncated=truncated)


async def handle_inbox_policy_set(input: InboxPolicySetInput) -> InboxPolicySetOutput:
    """Set the trust mode an inbox owner chose for a poster and task kind (Loom stores it, never
    changes it)."""

    inbox = await _load_readable_inbox(input.org, input.inbox)
    await _require_admin_side(input.org, inbox["owner_namespace"])
    # The table's automatic-trust columns (daily_cap, promote_after, require_human, streak)
    # stay at their zero values: loom stores the mode the owner set and never moves it itself.
    row: PolicyRow = {
        "org": input.org,
        "inbox": input.inbox,
        "poster": input.poster,
        "kind": input.kind,
        "mode": input.mode,
        "daily_cap": 0,
        "require_evidence": list(input.require_evidence),
        "promote_after": 0,
        "require_human": 0,
        "streak": 0,
        "set_by": _actor(f"process:{input.agent}"),
        "set_at": _naive(_now()),
        "version": repo.next_version(),
        "is_deleted": 1 if input.remove else 0,
    }
    await repo.insert_policy_version(row)
    if input.remove:
        return InboxPolicySetOutput(policy=None, removed=True)
    return InboxPolicySetOutput(policy=_policy_payload(row), removed=False)


async def handle_inbox_policy_list(input: InboxPolicyListInput) -> InboxPolicyListOutput:
    """List an inbox's trust policies."""

    await _load_readable_inbox(input.org, input.inbox)
    rows = await repo.fetch_policies(input.org, input.inbox)
    return InboxPolicyListOutput(policies=[_policy_payload(r) for r in rows])
