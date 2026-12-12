"""Payloads one indexed commit fixes (a diagram, a scope bundle or its count, a rename
plan, the paths changed since a base commit), cached at two levels: the caller's own
process cache, then `loom.code_commit_cache`, which every replica reads. The key and the
commit fix the answer, so an entry is never stale; only space bounds it.

Each kind's process cache is the caller's module-level `TtlCache` named
`code.commit.<kind>` (listed in `CACHE_NAMES`), conventionally 900 s, 256 entries and
32 MiB weighed by length."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from server.code.store.index import CodeRepo
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
# What a build answers: its payload and the degradation notes it took.
type _Built = tuple[dict[str, Any], list[degradations.Entry]]
# (org, namespace, key, commit) -> the build of that entry in flight in this process
_RUNNING: dict[tuple[str, str, str, str], asyncio.Task[_Built]] = {}


def canonical_json(value: Any) -> str:
    """`value` as one JSON text whatever order its mappings were built in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


class CommitCache:
    """One kind of per-commit payload. Every entry is keyed by (org, namespace), so one
    namespace's entry never serves another."""

    def __init__(
        self, kind: str, *, version: int, l1: TtlCache[tuple[str, str, str, str], str]
    ) -> None:
        if not _KIND.fullmatch(kind):
            raise ValueError(f"commit cache kind {kind!r} is not [a-z][a-z0-9_]{{0,31}}")
        if version < 1:
            raise ValueError(f"commit cache {kind}: version {version} is below 1")
        if l1.name != f"code.commit.{kind}":
            raise ValueError(f"commit cache {kind}: its process cache is named {l1.name!r}")
        self.kind = kind
        self.version = version
        self._l1 = l1

    def key(self, parts: Mapping[str, Any]) -> str:
        """`commit:<kind>:v<version>:<digest of parts>`; a new version is a new key."""
        digest = hashlib.sha256(canonical_json(parts).encode()).hexdigest()[:32]
        return f"commit:{self.kind}:v{self.version}:{digest}"

    async def get(
        self, org: str, ns: str, parts: Mapping[str, Any], *, commit: str
    ) -> dict[str, Any] | None:
        """The payload stored for `parts` at `commit` (a full sha), a fresh object on every
        call; None on a miss, a failed read or a malformed commit."""
        if not _COMMIT.fullmatch(commit):
            return None
        key = self.key(parts)
        if (text := self._l1.get((org, ns, key, commit))) is not None:
            return _payload(text)
        try:
            text = await CodeRepo().commit_cache_row(org, ns, key, commit=commit)
        except Exception as e:  # noqa: BLE001 — a cache read never fails the build it saves
            logger.debug("commit cache %s: read failed: %s", self.kind, e)
            return None
        if text is None or (payload := _payload(text)) is None:
            return None
        self._l1.put((org, ns, key, commit), text)
        return payload

    async def put(
        self, org: str, ns: str, parts: Mapping[str, Any], *, commit: str, payload: dict[str, Any]
    ) -> None:
        """Store `payload` for `parts` at `commit` in both levels; a payload over
        `code_search_memo_max_payload_bytes` stays in the process cache only."""
        if not _COMMIT.fullmatch(commit):
            return
        key = self.key(parts)
        text = canonical_json(payload)
        self._l1.put((org, ns, key, commit), text)
        cap = settings.code_search_memo_max_payload_bytes
        if cap and (size := len(text.encode())) > cap:
            logger.debug("commit cache %s: %d bytes kept in process only", self.kind, size)
            return
        try:
            await CodeRepo().insert_commit_cache_row(
                org, ns, key, commit=commit, kind=self.kind, payload=text
            )
        except Exception as e:  # noqa: BLE001 — a lost cache row costs one rebuild
            logger.debug("commit cache %s: write failed: %s", self.kind, e)

    async def get_or_build(
        self,
        org: str,
        ns: str,
        parts: Mapping[str, Any],
        *,
        commit: str,
        build: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """The stored payload, else `build()`'s. Concurrent misses of one entry in this
        process share one build, which a caller's cancellation does not stop; a failed
        build raises in each of them, and the next call builds again. The build is stored
        only when it noted no degradation and called no `degradations.unkeepable()` (as a
        build whose graph stamp moved does), and each caller's response lists its notes."""
        if (hit := await self.get(org, ns, parts, commit=commit)) is not None:
            return hit
        flight = (org, ns, self.key(parts), commit)
        if (task := _RUNNING.get(flight)) is None:
            task = asyncio.create_task(
                self._build(org, ns, parts, commit, build), name=f"code.commit.{self.kind}"
            )
            _RUNNING[flight] = task
            task.add_done_callback(partial(_finished, flight))
        payload, noted = await asyncio.shield(task)
        degradations.restore(noted)
        return copy.deepcopy(payload)

    async def _build(
        self,
        org: str,
        ns: str,
        parts: Mapping[str, Any],
        commit: str,
        build: Callable[[], Awaitable[dict[str, Any]]],
    ) -> _Built:
        with degradations.scoped() as noted:
            payload = await build()
            kept = degradations.keepable()
        if kept:
            await self.put(org, ns, parts, commit=commit, payload=payload)
        return payload, noted


def _finished(flight: tuple[str, str, str, str], task: asyncio.Task[_Built]) -> None:
    """Forget a finished build. Its failure is each waiter's; reading it here keeps a build
    every waiter left from being logged as a failure nobody retrieved."""
    _RUNNING.pop(flight, None)
    if not task.cancelled():
        task.exception()


def _payload(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
