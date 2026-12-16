"""A store's creation and the membership written beside a branch's registration, as Keeper
keeps it: the store's repository entry and its first member, a revival, the upgrade backfill,
a member joined or taken back.

Each is one write of the repository's key (`registry.mutate`), decided from the key as it was
read: the key is named for the repository, so two creations of one repository meet on one key
and one lands, and a join, a backfill or a revival reads whether the store is live, being
retired or retired in the same value it writes against (phase table rows J, B and V cannot
occur: there is no window between a forget's read of the members and its tombstone that a
write can land in).

What a caller decides stays with the caller and comes in as a callback: whether a new branch
may share (`shares`) and whether the store admits a member now (`admits`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from server.code.app.index.store_control.keeper import fleet, snapshot, state
from server.code.app.index.store_control.keeper.registry import (
    Change,
    keep,
    locate,
    mutate,
    write,
)
from server.code.domain.index import stores
from server.code.domain.index.remote import repo_key
from server.code.store.index.store_control import StoreKey
from server.core.ch import get_client
from server.core.errors import OverloadedError, ValidationError
from server.settings import settings

logger = logging.getLogger("loom.code_index.store_lifecycle")


def _retiring_refusal(what: str) -> OverloadedError:
    return OverloadedError(
        f"the store of {what} is being retired; retry once it is done", retry_after_s=30
    )


async def create_store(
    *,
    org: str,
    namespace: str,
    repo: str,
    git_remote: str,
    branch: str,
    classification: str,
    join_policy: str,
    path_prefixes: list[str],
    exclude: list[str],
    exclude_generated: bool,
    embed_exclude: list[str] | None = None,
    pinned: bool = False,
    chunk_id_seed: str = "",
    shares: Callable[[], Awaitable[bool]] | None = None,
) -> str:
    """The store of a repository: its repository entry and its first branch's member entry,
    one write of the key named for the repository. The first branch is recorded as the
    store's trunk for erasure succession, and the seed its chunk ids were computed with
    (`chunk_id_seed`, its own name unless it was built from another branch) seeds the
    store's chunk ids for good. A `pinned` first branch keeps chunk rows of its own and reads
    them plain (the branch an existing index is, when its repository gains a second branch).
    An unpinned first branch that is not org-readable (restricted, or not open) keeps content
    of its own; one that is joins its store, the creator's own grant being the only grant on
    the name and never one from outside the org.

    A repository that already holds a store is not given a second one. A live store a
    member names refuses the add (`REPO_EXISTS`): that branch is a member to add, and a
    second store would hold the same content twice. A tombstoned store — a repository
    whose last member left, or one whose creation was undone — is revived here: the same
    name and the same `id_seed`, so the chunk ids the branch computes are the ones it
    computed before. The store's content left with its last member (`release_member`), so a
    revived store starts empty. A store being retired answers OVERLOADED (retry).

    A failure after the write takes the entry back (`undo_creation`): a store nobody names
    is a `crs-` name no member reads and no removal reaches."""
    from server.code.app.index import repo_registry
    from server.code.store.index import CodeRepo

    key = state.key_for(org, repo_key(repo, git_remote))
    entry = repo_registry.row_to_config(
        {
            "org": org,
            "namespace": namespace,
            "repo": repo,
            "git_remote": git_remote,
            "git_branch": branch,
            "path_prefixes": path_prefixes,
            "exclude": exclude,
            "embed_exclude": embed_exclude or [],
            "exclude_generated": exclude_generated,
            "classification": classification,
            "join_policy": join_policy,
        }
    )
    digest = stores.profile_digest(entry)

    async def decide(
        cur: StoreKey | None,
    ) -> Change[tuple[str, dict[str, Any] | None, bool]]:
        prior = None if cur is None else dict(cur.body["repository"])
        if cur is not None and prior is not None and prior.get("retiring"):
            raise _retiring_refusal(repo)
        name = str(prior["namespace"]) if prior is not None else stores.new_store_name()
        # Read before the write: its failure (retried for free) leaves nothing to undo.
        member_store = name if not pinned and shares is not None and await shares() else ""
        # A revived store keeps the seed its rows were written with, so equal content gives
        # the same chunk id on the branch added again and its build adopts the stored rows.
        seed = str((prior or {}).get("id_seed") or "") or chunk_id_seed or namespace
        head: dict[str, Any] = {
            "namespace": name,
            "store": name,
            "repository": "",
            "repo_key": repo_key(repo, git_remote),
            "git_remote": git_remote,
            "trunk_namespace": namespace,
            "id_seed": seed,
            "profile_digest": digest,
            "rho_admit": float((prior or {}).get("rho_admit") or settings.code_store_rho_admit),
            "rho_evict": float((prior or {}).get("rho_evict") or settings.code_store_rho_evict),
            "external": False,
            "pinned": 0,
            "active": True,
            "retiring": False,
            "updated_at": state.now(),
        }
        member = state.member_entry(name, store=member_store, pinned=pinned)
        if (
            cur is not None
            and state.same_entry(prior, head)
            and state.same_entry(cur.body["members"].get(namespace), member, ignore=("store",))
        ):
            # This call's write is already in the key: its create was answered lost, or
            # another writer has built on it since. It is the store this call made; keep it
            # and answer the same, never REPO_EXISTS against it. (`store` is asked again of
            # the sharing rule above, so it is not what tells the entry apart.)
            return keep((name, prior, False))
        if (
            cur is not None
            and prior is not None
            and prior.get("active")
            and state.live_members(cur.body)
        ):
            raise ValidationError(
                f"{org} already holds a store for {repo_key(repo, git_remote)} "
                f"({prior['namespace']}); add the branch to it with code.repo.add_branch "
                "instead of the repository again",
                code="REPO_EXISTS",
            )
        fresh = prior is None or not prior.get("active")
        return write(state.new_body(org, head, {namespace: member}), (name, prior, fresh))

    done = await mutate(CodeRepo(), key, decide)
    name, prior, fresh = done.result
    try:
        # A branch added again under a name whose earlier incarnation was never purged:
        # its bindings would read as this build's own and be adopted from a store it does
        # not write, so they leave before the build starts. A losing create that kept the
        # winner's store drops nothing: its source may have published already.
        if fresh:
            await CodeRepo().drop_member_rows(org, namespace)
        await snapshot.read_stores()
    except Exception:  # any failure of the creation: the store goes, the error is re-raised
        try:
            await drop_store(org, name, namespace, prior)
        except Exception:  # noqa: BLE001 — report the failure that stopped the add
            logger.warning("code store %s/%s left behind by a failed creation", org, name)
        raise
    return name


async def convert_to_store(org: str, src: Any, *, join_policy: str = "") -> str:
    """Give the repository of `src`, an index that holds no store, its store, and return at
    once: `src` becomes a pinned member (its own chunk rows stay its read path, nothing in
    its namespace moves) of a store that takes the seed `src`'s chunk ids were computed
    with, and every other index of the repository that serves plain joins it as a pinned
    member too (`backfill_members`). Nothing is published here: each pinned member is
    published by its own ingest pass, in batches, and a branch added to the repository
    builds from `src` once `src`'s published marker names its head (`seed`). The sources
    serve plain throughout. A store is created only while every live process reads stores
    (`fleet.require_fleet_reads_stores`): until then the call answers OVERLOADED, retry.

    Two adds that find no store at once create one: the store's key is named for the
    repository, so one create lands, and the add that lost finds the store the first one
    wrote and joins it, so a repository never holds a store no member names."""
    from server.code.app.index import seed_state

    await fleet.require_fleet_reads_stores(get_client())
    seed = str((await seed_state.body(org, src.namespace)).get("chunk_id_seed") or src.namespace)
    await snapshot.read_stores()
    name = stores.membership(org, src.namespace)
    if not name:
        try:
            name = await create_store(
                org=org,
                namespace=src.namespace,
                repo=src.repo,
                git_remote=src.git_remote,
                branch=src.git_branch,
                classification=src.classification,
                join_policy=join_policy,
                path_prefixes=list(src.path_prefixes),
                exclude=list(src.exclude),
                exclude_generated=bool(getattr(src, "exclude_generated", True)),
                embed_exclude=list(src.embed_exclude),
                pinned=True,
                chunk_id_seed=seed,
            )
        except ValidationError as e:
            if e.extra.get("code") != "REPO_EXISTS":
                raise
            # another add created the store first: this index is a member to add to it
            await snapshot.read_stores()
            name = stores.membership(org, src.namespace)
            if not name:
                name = await _join_created(org, src)
    await backfill_members(org, src, name)
    return name


async def _join_created(org: str, src: Any) -> str:
    """`src` joins the store another add created for its repository, pinned."""
    from server.code.store.index import CodeRepo

    sk = await _store_of_repository(CodeRepo(), org, src)
    if sk is None:
        raise OverloadedError(
            f"another add is creating the store of {src.repo}; retry", retry_after_s=30
        )

    async def decide(cur: StoreKey | None) -> Change[str]:
        if cur is None or not cur.body["repository"].get("active"):
            raise _retiring_refusal(src.repo)
        if cur.body["repository"].get("retiring"):
            raise _retiring_refusal(src.repo)
        name = str(cur.body["repository"]["namespace"])
        if src.namespace in cur.body["members"] and cur.body["members"][src.namespace]["active"]:
            return keep(name)
        body = state.edited(cur.body)
        body["members"][src.namespace] = state.member_entry(name, pinned=True)
        return write(body, name)

    name = (await mutate(CodeRepo(), sk.key, decide)).result
    await snapshot.read_stores()
    return name


async def _store_of_repository(repo: Any, org: str, src: Any) -> StoreKey | None:
    key = state.key_for(org, repo_key(src.repo, src.git_remote))
    found: StoreKey | None = await repo.store_key(key)
    return found


async def backfill_members(org: str, src: Any, store: str) -> list[str]:
    """Every other index of `src`'s repository that serves plain (a self-service index no
    store holds, built before the repository had one) becomes a pinned member of `store`:
    it keeps serving its own rows and is published by its own ingest pass, its ids
    recomputed with the store's seed and its vectors copied by the recomputed id, never
    embedded again (`store_publish`). Idempotent; returns the namespaces joined now.

    The entries are written in one write of the store's key, decided from the key as it was
    read: a store the read finds retired takes no member, one being retired answers
    OVERLOADED, and the registry snapshot that names the indexes that serve plain is read
    first: a read that fails refuses the call (OVERLOADED, retry)."""
    from server.code.domain.index.repos import configured_repos
    from server.code.store.index import CodeRepo

    if not await snapshot.read_stores():
        raise OverloadedError(
            f"the store registry of {src.repo} could not be read; retry", retry_after_s=30
        )
    sk = await locate(CodeRepo(), org, store)
    if sk is None:
        return []
    key = repo_key(src.repo, src.git_remote)
    joining = sorted(
        c.namespace
        for c in configured_repos()
        if c.org == org
        and c.source == "registry"
        and c.namespace != src.namespace
        and repo_key(c.repo, c.git_remote) == key
        and stores.member(org, c.namespace) is None
    )
    if not joining:
        return []

    async def decide(cur: StoreKey | None) -> Change[list[str]]:
        if cur is None or not cur.body["repository"].get("active"):
            return keep([])
        if cur.body["repository"].get("retiring"):
            raise _retiring_refusal(src.repo)
        body = state.edited(cur.body)
        joined: list[str] = []
        wrote = False
        for ns in joining:
            want = state.member_entry(store, pinned=True)
            have = body["members"].get(ns)
            if have is None:
                body["members"][ns] = want
                wrote = True
                joined.append(ns)
            elif state.same_entry(have, want):
                joined.append(ns)  # an earlier attempt's write is in the key: same answer
        return write(body, joined) if wrote else keep(joined)

    joined = (await mutate(CodeRepo(), sk.key, decide)).result
    await snapshot.read_stores()
    return joined


async def drop_store(
    org: str, name: str, namespace: str, prior: dict[str, Any] | None = None
) -> None:
    """Undo `create_store` when the branch's registration failed: the member and, when it
    was the last live member, the repository both made inactive, in one write. Another
    member that joined after the create keeps the store live. The store holds nothing
    yet. A store that was revived goes back to the entry it was revived from, inactive,
    with its repository key, remote and `id_seed`: the retry finds it by that key and
    takes the same name and seed, instead of creating a second store."""
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    sk = await locate(repo, org, namespace)
    if sk is None:
        return

    async def decide(cur: StoreKey | None) -> Change[None]:
        if cur is None or namespace not in cur.body["members"]:
            return keep(None)
        m, head = cur.body["members"][namespace], cur.body["repository"]
        if (
            not m.get("active")
            and m.get("toggle") is None
            and not m.get("joining")
            and not head.get("active")
            and not head.get("retiring")
        ):
            return keep(None)  # this call's write is in the key: nothing is left to change
        body = state.edited(cur.body)
        body["members"][namespace].update(active=False, toggle=None, joining=False)
        body["members"][namespace]["updated_at"] = state.now()
        live = state.live_members(body)
        if live:
            # Another member joined after this create landed: the store stays live, only
            # this branch's registration is undone. A trunk that was this member hands
            # its name on to a live member.
            if str(body["repository"].get("trunk_namespace") or "") == namespace:
                body["repository"]["trunk_namespace"] = live[0]
                if str(body["repository"].get("id_seed") or "") == namespace:
                    body["repository"]["id_seed"] = live[0]
            body["repository"]["active"] = True
            body["repository"]["retiring"] = False
            body["repository"]["updated_at"] = state.now()
            return write(body, None)
        if prior is not None:
            body["repository"] = {**prior, "active": False, "retiring": False}
        else:
            body["repository"].update(active=False, retiring=False)
        body["repository"]["updated_at"] = state.now()
        return write(body, None)

    await mutate(repo, sk.key, decide)
    await snapshot.read_stores()


async def join_store(
    org: str,
    source: str,
    namespace: str,
    *,
    org_readable: bool,
    pinned: bool = False,
    admits: Callable[[str, Any], Awaitable[bool]],
) -> str | None:
    """None when `source` is a member of no store. Otherwise the new branch is a member of
    `source`'s repository: its entry is written in one write of the store's key, naming the
    store it shares, or '' for a member with content of its own: a pinned branch, a branch
    that is not org-readable (it could never be eligible to share), or a store whose last
    recorded scan factor is above its admission mark. Returns that store.

    The write is decided from the key as it was read, the one the last member's forget
    marks `retiring` in: a join that reads a store being retired answers OVERLOADED, and one
    that reads it retired is a member of none (a store whose repository entry is retired is
    no store to join)."""
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    sk = await locate(repo, org, source)
    if sk is None:
        return None

    async def decide(cur: StoreKey | None) -> Change[str | None]:
        if cur is None:
            return keep(None)
        m = cur.body["members"].get(source)
        head = cur.body["repository"]
        if m is None or not m.get("active") or not head.get("active"):
            return keep(None)
        if head.get("retiring"):
            raise _retiring_refusal(source)
        store = ""
        if not pinned and org_readable and await admits(org, state.store_of_head(org, head)):
            # A shared-only member: an older build would read its namespace as one with no chunks.
            await fleet.require_fleet_reads_stores(get_client())
            store = str(head["namespace"])
        entry = state.member_entry(str(head["namespace"]), store=store, pinned=pinned)
        if state.same_entry(cur.body["members"].get(namespace), entry):
            return keep(store)  # this call's write is in the key: same answer, no second write
        body = state.edited(cur.body)
        body["members"][namespace] = entry
        return write(body, store)

    store = (await mutate(repo, sk.key, decide)).result
    await snapshot.read_stores()
    return store


async def leave_store(org: str, namespace: str) -> None:
    """Undo `join_store` when the branch's registration failed."""
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    sk = await locate(repo, org, namespace)
    if sk is None:
        return

    async def decide(cur: StoreKey | None) -> Change[None]:
        if cur is None or namespace not in cur.body["members"]:
            return keep(None)
        m = cur.body["members"][namespace]
        if not m.get("active") and m.get("toggle") is None and not m.get("joining"):
            return keep(None)  # this call's write is in the key: nothing is left to change
        body = state.edited(cur.body)
        body["members"][namespace].update(active=False, toggle=None, joining=False)
        body["members"][namespace]["updated_at"] = state.now()
        return write(body, None)

    await mutate(repo, sk.key, decide)
    await snapshot.read_stores()
