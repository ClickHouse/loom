"""Code stores: the registry snapshot of the stores' keys (no I/O).

A repository with more than one branch keeps a store: a hidden `crs-` namespace that no
token names. Every branch is a peer member of it. A member keeps its namespace, graph
and state; it is either unpinned, with its chunk content living once in the store, or
pinned, with chunk rows of its own that it reads plain, no join. `store_of` answers which
store a member reads its chunks through ('' for a pinned member) and refuses until the
registry is read, so a member never reads its own empty partition as if it held nothing;
`membership` answers which store a member belongs to, pinned or not.

An unpinned member writes its chunks into its store (`server.code.app.index.store_write`),
and a branch added to a repository is built into the store from its base. A store is
created, and a member is shared-only (unpinned, its chunks only in the store), only while
every live process reads stores (`store_fleet.fleet_reads_stores`).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any

from server.code.domain.index.repos import RegistryUnread, RepoConfig

# A store's name: the prefix and 24 hex digits, like a knowledge mirror's `acl-` name.
STORE_PREFIX = "crs-"
# loom.code_stores.row_kind
REPOSITORY_ROW = "repository"
MEMBER_ROW = "member"
# The member rows: which store chunks a member holds, with its own lines.
MEMBERS_TABLE = "loom.code_chunk_members"


# 268_code_chunk_member_doc_lines.sql is the last store migration: a build below it
# reads no store or not every store table (tests/unit/test_code_repo_self_service.py
# ties it to the file).
STORES_MIGRATION = 268


def new_store_name() -> str:
    """A fresh store name (`crs-` and 24 hex digits)."""
    return STORE_PREFIX + secrets.token_hex(12)


@dataclass(frozen=True)
class Store:
    """A repository's store, keyed by its name."""

    org: str
    store: str
    repo_key: str
    git_remote: str
    trunk_namespace: str
    id_seed: str
    profile_digest: str
    rho_admit: float
    rho_evict: float


@dataclass(frozen=True)
class Member:
    """A member namespace of a repository's store: `repository` names the store
    whatever the member reads, and `store` is '' for a member that keeps content of its
    own (outside the store boundary). `pinned` marks a member whose own chunk rows are
    its read path, kept in step with the store; its `store` is ''."""

    org: str
    namespace: str
    repository: str
    store: str
    external: bool
    pinned: bool = False


_stores: dict[tuple[str, str], Store] = {}
_members: dict[tuple[str, str], Member] = {}
_loaded = False
_reads: dict[str, int] = {}


def set_store_rows(rows: list[dict[str, Any]]) -> None:
    """Replace the snapshot with a read of the registry (active rows only). The snapshot
    holds the revision of each store's key it read, inactive stores included: a membership
    switch is a write of its key, so a process whose revision of the key is at or above the
    switch's maps its members as the switch left them."""
    global _stores, _members, _loaded, _reads
    stores: dict[tuple[str, str], Store] = {}
    members: dict[tuple[str, str], Member] = {}
    reads = {
        str(r["key"]): int(r.get("version") or 0)
        for r in rows
        if r.get("row_kind") == REPOSITORY_ROW and r.get("key")
    }
    for r in rows:
        if not r.get("active"):
            continue
        org, ns = str(r["org"]), str(r["namespace"])
        if r.get("row_kind") == REPOSITORY_ROW:
            stores[(org, ns)] = Store(
                org=org,
                store=ns,
                repo_key=str(r.get("repo_key") or ""),
                git_remote=str(r.get("git_remote") or ""),
                trunk_namespace=str(r.get("trunk_namespace") or ""),
                id_seed=str(r.get("id_seed") or ""),
                profile_digest=str(r.get("profile_digest") or ""),
                rho_admit=float(r.get("rho_admit") or 0),
                rho_evict=float(r.get("rho_evict") or 0),
            )
        elif r.get("row_kind") == MEMBER_ROW:
            members[(org, ns)] = Member(
                org=org,
                namespace=ns,
                repository=str(r.get("repository") or ""),
                store=str(r.get("store") or ""),
                external=bool(r.get("external")),
                pinned=bool(r.get("pinned")),
            )
    _stores, _members, _reads = stores, members, reads
    _loaded = True  # last: no reader sees a first read before all of it


def registry_reads() -> dict[str, int]:
    """The key revisions the snapshot was read at (empty before the first read)."""
    return dict(_reads) if _loaded else {}


def stores_unread() -> bool:
    """The registry has not reached the snapshot since the process started."""
    return not _loaded


def member(org: str, namespace: str) -> Member | None:
    """`namespace`'s member row, or None for a namespace no store holds. RegistryUnread
    until the registry is read."""
    if not _loaded:
        raise RegistryUnread("the multi-branch repository registry is not read yet; retry")
    return _members.get((org, namespace))


def store_of(org: str, namespace: str) -> str:
    """The store `namespace` reads its chunk content through: '' for a namespace no store
    holds, for a pinned member and for a member with content of its own. RegistryUnread
    until the registry is read: a member read before then would find its own partition
    empty and answer as if it held nothing."""
    m = member(org, namespace)
    return "" if m is None or m.pinned else m.store


def membership(org: str, namespace: str) -> str:
    """The store `namespace` is a member of, pinned or not: '' for a namespace no store
    holds. Where `store_of` answers what a read goes through, this answers where the
    namespace's content is published and released. RegistryUnread until the registry
    is read."""
    m = member(org, namespace)
    return m.repository if m is not None else ""


def is_pinned(org: str, namespace: str) -> bool:
    """`namespace` is a pinned member (no I/O). False before the registry is read: a
    status row says not-pinned rather than failing the listing."""
    m = _members.get((org, namespace)) if _loaded else None
    return m is not None and m.pinned


def pinned_branch(org: str, namespace: str) -> bool:
    """What `code.repos` and `code.index_status` report as `pinned`: the namespace reads its
    own chunk rows, no join. True for a namespace no store holds (a pinned branch from day
    one: it becomes the store's pinned source when a second branch is added), for a pinned
    member and for a member with content of its own; False for a member that reads through
    its store (no I/O). False before the registry is read: a status row says not-pinned
    rather than failing the listing. A branch whose access keeps it out of the shared
    store reads as pinned too: it has content of its own; `store_share` says which it is."""
    if not _loaded:
        return False
    m = _members.get((org, namespace))
    return m is None or m.pinned or not m.store


SHARE_RULE = "a store is shared only among org-readable indexes"


def store_share(
    org: str, namespace: str, *, org_readable: bool, join_policy: str = ""
) -> tuple[bool, str]:
    """Whether `namespace` shares content through its repository's store, and when it does
    not, why in words a caller can act on (no I/O). A member shares while its index is
    org-readable (a standard index with an open join policy); a member kept out of the rule
    holds content of its own, and nothing reads that from `pinned`."""
    if not _loaded:
        return False, "the store registry is not read yet; ask again shortly"
    m = _members.get((org, namespace))
    if m is None:
        return (
            False,
            "no store: the repository has a single index; a store starts when a second "
            "branch is added",
        )
    if not org_readable:
        why = f"join_policy {join_policy}: " if join_policy else "not org-readable: "
        return (
            False,
            f"{why}{SHARE_RULE}; set join_policy open on a standard index to share "
            "(a restricted index never shares)",
        )
    if m.store or m.pinned:
        return True, ""
    return (
        False,
        "keeps content of its own: the store's scan factor was above its admission mark "
        "when it joined, or a grant outside the org rule reaches it",
    )


def store(org: str, name: str) -> Store | None:
    """The repository row of store `name`, or None (no I/O)."""
    return _stores.get((org, name))


def members_of(org: str, name: str) -> list[str]:
    """The namespaces that read their content through store `name`, by name (no I/O)."""
    return sorted(m.namespace for m in _members.values() if m.org == org and m.store == name)


def pinned_members_of(org: str, name: str) -> list[str]:
    """The pinned members of store `name`, by name (no I/O): the namespaces that publish
    their own chunk rows, vectors included, into it."""
    return sorted(
        m.namespace for m in _members.values() if m.org == org and m.repository == name and m.pinned
    )


def recorded_trunk(org: str, namespace: str) -> str:
    """The trunk recorded for the repository `namespace` is a member of, '' for a
    namespace no store holds or before the registry is read (no I/O). The role is fixed when
    the repository is created and moves only by an explicit step, such as the trunk's
    erasure handing it on."""
    m = _members.get((org, namespace)) if _loaded else None
    s = _stores.get((org, m.repository)) if m is not None else None
    return s.trunk_namespace if s is not None else ""


def profile_digest(cfg: RepoConfig) -> str:
    """The extraction profile of an entry, as members of one store must share it: the
    paths indexed and refused and the embed exclusions decide which chunks exist and
    which carry a vector."""
    profile = {
        "path_prefixes": sorted(p for p in cfg.path_prefixes if p),
        "exclude": sorted(cfg.exclude),
        "exclude_generated": cfg.exclude_generated,
        "embed_exclude": sorted(cfg.embed_exclude),
        "include_contrib": cfg.include_contrib,
        "include_contrib_paths": sorted(cfg.include_contrib_paths),
        "ignore_file": cfg.ignore_file,
    }
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def reset_for_tests() -> None:
    """No registry read yet and an empty snapshot."""
    global _stores, _members, _loaded, _reads
    _stores, _members, _loaded, _reads = {}, {}, False, {}
