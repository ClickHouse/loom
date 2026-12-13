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
from server.observability import degradations
from server.operations.base import Role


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
