"""The `base` of `code.repo.add_branch`: the indexed branches a new branch may be built
from (`server.code.app.index.seed`).

A named base is authorized or the call refuses: an index of the same repository, one
the caller can read, no stricter than the new branch, and indexed with no first index
under way (what it still owes is carried into the new branch). Without one,
the candidates are every indexed branch of the repository the caller can read and that
is no stricter; the build picks the one whose files differ least from the new branch's
head, or builds in full when none qualifies then.
"""

from __future__ import annotations

from typing import Any

from server.auth import authz
from server.code.app.index.repo_registry import refresh_db_repos
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.listed_names import quoted_name


async def _readable(org: str, ns: str) -> bool:
    """Whether the caller reads `ns` (VIEWER through the gate). A refusal the gate
    could not verify refuses the call."""
    verdict = await authz.row_reach(org, ns, authz.Role.VIEWER)
    if verdict is None:
        raise BackendUnavailableError(
            f"whether you can read {quoted_name(ns)} cannot be checked; retry"
        )
    return verdict


async def _stricter(org: str, ns: str, *, restricted: bool) -> bool:
    """Whether `ns` is restricted while the new branch is not."""
    from server.auth.directory import ClassificationUnavailable
    from server.identity.app.namespace_classification import is_restricted

    if restricted:
        return False
    try:
        return await is_restricted(org, ns)
    except ClassificationUnavailable:
        raise BackendUnavailableError(
            f"the classification of {quoted_name(ns)} cannot be read; retry"
        ) from None


async def seed_bases(target: Any, base: str, *, restricted: bool) -> list[str]:
    """The namespaces the new branch (`target`: the entry it will be, the entry it is
    added from with its own namespace and branch) may be built from, the named `base`
    alone when one is given. `restricted`: the new branch will be."""
    from server.code.app.index import seed
    from server.code.domain.index.repos import (
        configured_repos,
        externally_indexed,
        repo_for_namespace,
    )
    from server.code.store.index import CodeRepo

    org = target.org
    if not base:
        out: list[str] = []
        for c in sorted(configured_repos(), key=lambda c: c.namespace):
            # another instance builds its index: this one holds no clone to read it from
            if c.namespace in out or externally_indexed(c) or not seed.same_repository(c, target):
                continue
            if c.namespace == target.namespace:
                continue
            if await _readable(org, c.namespace) and not await _stricter(
                org, c.namespace, restricted=restricted
            ):
                out.append(c.namespace)
        return out
    await refresh_db_repos(force=True)
    cfg = repo_for_namespace(org, base)
    # An index the caller cannot read is answered as one that does not exist.
    if cfg is None or not await _readable(org, base):
        raise ValidationError(f"{base} is not a repository index you can read", code="BASE_UNKNOWN")
    if not seed.same_repository(cfg, target):
        raise ValidationError(
            f"{base} indexes another repository; a branch is built from a branch of its own",
            code="BASE_OTHER_REPOSITORY",
        )
    if await _stricter(org, base, restricted=restricted):
        raise ValidationError(
            f"{base} is restricted and the new branch would not be; add the branch from "
            "a restricted index of the repository",
            code="BASE_STRICTER",
        )
    if why := await seed.base_refusal(CodeRepo(), cfg, target):
        raise ValidationError(
            f"{base} cannot be built from now: {why}; retry once that is done, or "
            "leave `base` empty",
            code="BASE_NOT_READY",
        )
    return [base]
