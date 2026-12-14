"""Whether the caller reads a repository's code, asked once per code namespace a page names.

A document's anchors carry code details (paths, names, lines, commits) of a repository;
only a caller who reads that repository's trunk code namespace is served them, and an
unreadable repository answers as an unknown one.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Collection

from server.auth.authz import row_reach
from server.code.app.repo_scope import Repository, repositories_by_id, resolve_repository
from server.code.domain.index.repos import RegistryUnread
from server.observability import degradations
from server.operations.base import Role


async def readable_repo(org: str, ref: str) -> Repository | None:
    """The configured repository `ref` names when the caller reads its trunk code
    namespace; None for an unknown one and for one the caller cannot read, alike. A
    grant that could not be read refuses. RegistryUnread propagates (a 503 to retry),
    so an unread registry never reads as an unknown name."""
    repo = resolve_repository(org, ref)
    if repo is None:
        return None
    return repo if await CodeReaders(org).reads(repo.code_namespace) else None


def repo_display_names(org: str) -> dict[str, str]:
    """repo id -> its display name, the trunk code namespace (the name `--repo` takes), for
    every repository configured in `org`; {} while the registry is unread (a note then
    names a repository by its id)."""
    try:
        return {rid: repo.code_namespace for rid, repo in repositories_by_id(org).items()}
    except RegistryUnread:
        return {}


class CodeReaders:
    """Whether the caller reads a repository's trunk code namespace, asked once per code
    namespace for the life of this object (one page of one request, or one write wave
    whose plans ask concurrently). An answer that could not be verified reads as no."""

    def __init__(self, org: str) -> None:
        self.org = org
        self._known: dict[str, bool] = {}
        # Concurrent callers of one code namespace wait for the first one's answer.
        self._asking: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def reads(self, code_namespace: str) -> bool:
        if not code_namespace:
            return False
        async with self._asking[code_namespace]:
            if code_namespace not in self._known:
                verdict = await row_reach(self.org, code_namespace, Role.VIEWER)
                if verdict is None:
                    degradations.partial("knowledge", "code_reader_unverified", code_namespace)
                self._known[code_namespace] = bool(verdict)
        return self._known[code_namespace]

    async def reads_many(self, code_namespaces: Collection[str]) -> dict[str, bool]:
        distinct = sorted(set(code_namespaces))
        answers = await asyncio.gather(*(self.reads(cns) for cns in distinct))
        return dict(zip(distinct, answers, strict=True))
