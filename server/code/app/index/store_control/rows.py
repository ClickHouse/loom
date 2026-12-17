"""The rows of loom.code_stores as the control contract hands them out (no I/O).

Every implementation of `CodeStoreControl` reads the registry as a list of dicts in the
columns of `REGISTRY_COLUMNS` (plus `version` and `updated_at`), whichever store holds them.
These selectors answer the questions the sweep and the toggles ask of such a list, so they
do not depend on the implementation.
"""

from __future__ import annotations

from typing import Any

from server.code.domain.index import stores


def members(rows: list[dict[str, Any]], org: str, store: str) -> list[str]:
    return sorted(
        str(r["namespace"])
        for r in rows
        if r.get("active")
        and r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and str(r.get("store") or "") == store
    )


def store_named_by(m: dict[str, Any] | None) -> str:
    """The store a member row belongs to: the one it reads through, or the one a pinned
    member publishes into. '' for a member with content of its own."""
    if m is None:
        return ""
    return str(m.get("store") or (m.get("repository") if m.get("pinned") else "") or "")


def belonging(rows: list[dict[str, Any]], org: str, store: str) -> list[str]:
    """Every member that names `store`, pinned or not: the members whose rows keep its
    chunks alive. `members` answers the ones that read it."""
    return sorted(
        str(r["namespace"])
        for r in rows
        if r.get("active")
        and r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and (
            str(r.get("store") or "") == store or (r.get("pinned") and r.get("repository") == store)
        )
    )


def pinned_members(rows: list[dict[str, Any]], org: str, store: str) -> set[str]:
    """The store's pinned members: they read content of their own, so eligibility does not
    gate their reads and an eviction never picks one (moving one out would copy the store's
    rows into a namespace that holds its own). Eligibility gates what they publish."""
    return {
        str(r["namespace"])
        for r in rows
        if r.get("active")
        and r.get("row_kind") == stores.MEMBER_ROW
        and str(r["org"]) == org
        and str(r.get("repository") or "") == store
        and r.get("pinned")
    }


async def eligible(org: str, members: list[str]) -> list[str]:
    from server.code.store.index.content_store import member_eligible

    return [m for m in members if await member_eligible(org, m)]


def member_row(rows: list[dict[str, Any]], org: str, namespace: str) -> dict[str, Any] | None:
    return next(
        (
            r
            for r in rows
            if r.get("row_kind") == stores.MEMBER_ROW
            and str(r["org"]) == org
            and str(r["namespace"]) == namespace
        ),
        None,
    )


def repository_row(rows: list[dict[str, Any]], org: str, store: str) -> dict[str, Any] | None:
    return next(
        (
            r
            for r in rows
            if r.get("row_kind") == stores.REPOSITORY_ROW
            and str(r["org"]) == org
            and str(r["namespace"]) == store
        ),
        None,
    )


# The columns of a loom.code_stores row a new version mirrors.
REGISTRY_COLUMNS = (
    "org",
    "namespace",
    "row_kind",
    "store",
    "repository",
    "repo_key",
    "git_remote",
    "trunk_namespace",
    "id_seed",
    "profile_digest",
    "rho_admit",
    "rho_evict",
    "external",
    "pinned",
    "active",
)
