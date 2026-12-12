"""code.repo_group.list, code.repo_group.set and code.repo_group.delete.

A caller sees a group when it reads one of its members (`repos.listing_gates`, the gate
`code.repos` lists each repository by): the members it can request are named, the ones
it cannot see counted. Only an admin of every member, old and new, edits a group. An edit
runs under a claim on the group's name, since ClickHouse has no compare-and-set: of two
edits that read one version, the second waits, reads the first one's row and answers 409
on its `if_version`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.auth.authz import may_act_in_org, row_in_scope, scope_refusal
from server.auth.context import current_auth
from server.code.api.models_repo_groups import (
    CodeRepoGroupDeleteInput,
    CodeRepoGroupDeleteOutput,
    CodeRepoGroupListInput,
    CodeRepoGroupListOutput,
    CodeRepoGroupSetInput,
    CodeRepoGroupSetOutput,
    RepoGroup,
)
from server.code.app import groups
from server.code.app.common import require_code_intel
from server.code.app.repos import listing_gates
from server.code.domain.repo_groups import (
    MAX_GROUPS_PER_ORG,
    MIN_GROUP_MEMBERS,
    GroupRecord,
    member_diff,
    next_version,
    normalise_members,
    refusal_text,
)
from server.code.store import repo_groups as store
from server.core import leases
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.observability.audit import digest
from server.operations.base import Role

_SET = "code.repo_group.set"
_DELETE = "code.repo_group.delete"


def _acting_org(org: str) -> str:
    """The org an edit acts in, refused for a caller of another org."""
    org = groups.org_of(org)
    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        raise AuthInsufficientError(f"principal cannot act in org {org!r}")
    return org


@asynccontextmanager
async def _claim(org: str, name: str) -> AsyncIterator[None]:
    """The deployment-wide claim on one group's name, for the read, checks and write of
    one edit. 503 when another edit holds it past the wait."""
    # An edit is two reads, at most 32 grant checks and one insert; the TTL is margin.
    async with leases.holding(f"code.repo_group/{org}/{name}", ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError(
                f"another edit of repository group {name!r} is in progress; retry shortly"
            )
        yield


def _check_version(name: str, if_version: int | None, live: GroupRecord | None) -> None:
    """The edit's precondition: `if_version` 0 creates only, n replaces version n only."""
    if if_version is None:
        return
    if if_version == 0 and live is not None:
        raise PreconditionFailedError(
            f"repository group {name!r} exists; send its version as if_version to replace "
            "it, or choose another name",
            current_version=live.version,
        )
    if if_version > 0 and (live is None or live.version != if_version):
        raise PreconditionFailedError(
            "repository group changed since it was read; read it again with "
            "code.repo_group.list and send its version as if_version",
            current_version=live.version if live else 0,
        )


async def _require_admin(
    op: str, org: str, name: str, members: Sequence[str], *, typed: Collection[str] = ()
) -> None:
    """Refuse unless the caller is admin on every one of `members`. The refusal names a
    refused member the directory lists to the caller, and one the caller `typed`, with
    the same words whether that one is hidden, unknown or visible, so an edit is no way
    to learn which namespaces exist; the rest it counts. A check that cannot decide
    refuses (`row_in_scope`)."""
    ok = await asyncio.gather(*(row_in_scope(org, m, Role.ADMIN) for m in members))
    refused = [m for m, admin in zip(members, ok, strict=True) if not admin]
    if not refused:
        return
    gates = await listing_gates(current_auth(), org, refused)
    named = [m for m in refused if gates.get(m) is not None or m in typed]
    hidden = len(refused) - len(named)
    err = await scope_refusal(
        refusal_text(op, "maintain", name, named, hidden), Role.ADMIN, org, *refused
    )
    err.extra.update(repo_group=name, not_maintained=named, hidden_members=hidden)
    raise err


async def _indexed(org: str) -> set[str]:
    """The org's configured code namespaces."""
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.code.domain.index.repos import configured_repos

    await refresh_db_repos()
    return {c.namespace for c in configured_repos() if c.org == org}


def _wire(
    rec: GroupRecord, gates: Mapping[str, bool | None], admin: Mapping[str, bool]
) -> RepoGroup:
    """The group as this caller sees it: `gates` are the listing gates of its indexed
    members (a member absent is no longer indexed), `admin` whether the caller is admin
    on each member it reads whole."""
    unreadable = [m for m in rec.members if gates.get(m) is False]
    hidden = sum(1 for m in rec.members if m in gates and gates[m] is None)
    readable = not unreadable and not hidden
    return RepoGroup(
        repo_group=rec.repo_group,
        members=[m for m in rec.members if gates.get(m) is not None],
        description=rec.description,
        readable=readable,
        maintainer=readable and all(admin.get(m, False) for m in rec.members),
        unreadable=unreadable,
        hidden_members=hidden,
        not_indexed=sum(1 for m in rec.members if m not in gates),
        version=rec.version,
        updated_at=as_aware_utc(rec.updated_at).isoformat(),
    )


async def handle_code_repo_group_list(input: CodeRepoGroupListInput) -> CodeRepoGroupListOutput:
    """Every group of the org with a member the caller reads, or those holding
    `namespace` when the caller reads it. A caller of another org, and one that does not
    read `namespace`, get [] as for an org with no group."""
    require_code_intel()
    org = groups.org_of(input.org)
    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        return CodeRepoGroupListOutput(groups=[])
    recs = [
        r
        for r in await groups.org_groups(org)
        if not input.namespace or input.namespace in r.members
    ]
    if not recs:
        return CodeRepoGroupListOutput(groups=[])
    gates = await listing_gates(auth, org, {m for r in recs for m in r.members})
    if input.namespace and gates.get(input.namespace) is not True:
        return CodeRepoGroupListOutput(groups=[])
    visible = [r for r in recs if any(gates.get(m) is True for m in r.members)]
    # Whether the caller maintains a group matters only where it reads every indexed
    # member; the flag decides nothing shown, so a check that cannot decide is just "no".
    whole = [r for r in visible if all(gates.get(m, True) for m in r.members)]
    asked = list(dict.fromkeys(m for r in whole for m in r.members))
    ok = await asyncio.gather(
        *(row_in_scope(org, m, Role.ADMIN, hides_answer=False) for m in asked)
    )
    admin = dict(zip(asked, ok, strict=True))
    return CodeRepoGroupListOutput(groups=[_wire(r, gates, admin) for r in visible])


async def handle_code_repo_group_set(input: CodeRepoGroupSetInput) -> CodeRepoGroupSetOutput:
    """Create or replace a group. The caller must be admin on every member of the group
    as stored and as sent; every member sent must be an indexed code namespace of the
    org."""
    require_code_intel()
    org = _acting_org(input.org)
    name = input.repo_group
    new = normalise_members(input.members)
    if len(new) < MIN_GROUP_MEMBERS:
        raise ValidationError(
            f"{_SET}: a repository group needs at least {MIN_GROUP_MEMBERS} distinct members"
        )
    async with _claim(org, name):
        old = await store.fetch_group(org, name)
        live = old if old is not None and not old.is_deleted else None
        _check_version(name, input.if_version, live)
        live_old = live.members if live else ()
        await _require_admin(_SET, org, name, list(dict.fromkeys([*live_old, *new])), typed=new)
        # Reached only by an admin of every name sent: one who could list them anyway.
        indexed = await _indexed(org)
        unknown = [m for m in new if m not in indexed]
        if unknown:
            raise ValidationError(
                f"{_SET}: not indexed code namespaces of org {org!r}: {', '.join(unknown)}"
            )
        if live is None and len(await store.groups_of_org(org, fresh=True)) >= MAX_GROUPS_PER_ORG:
            raise ValidationError(
                f"{_SET}: this org has {MAX_GROUPS_PER_ORG} repository groups; delete one first"
            )
        now = naive_utc_now()
        base = old.version if old else 0
        rec = GroupRecord(
            org=org,
            repo_group=name,
            members=tuple(new),
            description=input.description,
            created_at=live.created_at if live else now,
            updated_at=now,
            is_deleted=False,
            version=next_version(base, time.time_ns()),
        )
        await store.write_group(rec, base_version=base)
        groups.invalidate(org)
    added, removed = member_diff(live_old, new)
    # Admin on every member, each of them indexed: each is readable, and maintained.
    every = dict.fromkeys(new, True)
    return CodeRepoGroupSetOutput(
        group=_wire(rec, every, every), created=live is None, added=added, removed=removed
    )


async def handle_code_repo_group_delete(
    input: CodeRepoGroupDeleteInput,
) -> CodeRepoGroupDeleteOutput:
    """Delete a group: a version marked deleted, so a later create continues its
    versions. The caller must be admin on every stored member."""
    require_code_intel()
    org = _acting_org(input.org)
    name = input.repo_group
    async with _claim(org, name):
        old = await store.fetch_group(org, name)
        if old is None or old.is_deleted:
            raise NotFoundError(f"{_DELETE}: no repository group {name!r}")
        await _require_admin(_DELETE, org, name, old.members)
        gone = dataclasses.replace(
            old,
            updated_at=naive_utc_now(),
            is_deleted=True,
            version=next_version(old.version, time.time_ns()),
        )
        await store.write_group(gone, base_version=old.version)
        groups.invalidate(org)
    return CodeRepoGroupDeleteOutput(repo_group=name, deleted=True, members=list(old.members))


def group_audit_subject(input: Any, response: Any) -> dict[str, Any]:
    """A set's or a delete's audit row: the group, its members, what changed and the
    version written. The description is recorded as a digest, never as text."""
    group = response.get("group") or {}
    description = getattr(input, "description", "")
    return {
        "org": groups.org_of(input.org),
        "repo_group": input.repo_group,
        "members": sorted(group.get("members") or response.get("members") or []),
        "added": response.get("added", []),
        "removed": response.get("removed", []),
        "created": bool(response.get("created", False)),
        "deleted": bool(response.get("deleted", False)),
        "version": int(group.get("version") or 0),
        **({"description": digest(description)} if description else {}),
    }


def group_audit_namespace(input: Any, response: Any) -> str:
    """The namespace a set's or a delete's audit row is filed under: its smallest member."""
    members = (response.get("group") or {}).get("members") or response.get("members") or []
    return min(members) if members else ""
