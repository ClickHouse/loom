"""loom as a Strands Agents ``MemoryStore``.

The Strands SDK's Memory Manager consumes any object with ``add()`` and
``search()`` (its ``MemoryStore`` protocol) and folds the results into the
model input before each call. This adapter gives a Strands agent loom's
memory — dedup on write, conflict detection, validity dates,
calibrated abstention — through the SDK's own ``Agent``.

Usage::

    from loom import Agent
    from loom.integrations.strands import LoomMemoryStore
    from strands import Agent as StrandsAgent
    from strands.memory import MemoryManager

    async with Agent(org="acme", namespace="support", agent="assistant") as loom_agent:
        store = LoomMemoryStore(loom_agent, tags=["customer"])
        agent = StrandsAgent(memory_manager=MemoryManager(stores=[store], add_tool_config=True))
        agent("Which seat should I pick for my December trip?")

Identity (org, namespace, agent) comes from the loom ``Agent``; the
Strands side never sees a partition key. Tenant isolation is loom's
namespace authorisation, not a caller-supplied prefix.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loom.integrations._session_protection import _CallbackProtection
from loom.memory import _search_result
from loom.per_item import warn_kept
from loom.session_protection import automatic_roots

if TYPE_CHECKING:
    from loom.agent import Agent

try:  # the framework is optional — only the protocol shape is needed here
    from strands.memory import MemoryEntry
except Exception:  # noqa: BLE001 — ImportError or a strands version without it

    @dataclass
    class MemoryEntry:  # type: ignore[no-redef]
        """Structural twin of ``strands.memory.MemoryEntry`` for environments
        without the Strands SDK installed (tests, type checks)."""

        content: str
        store_name: str | None = None
        metadata: dict[str, Any] | None = field(default=None)


_META_KEYS_KEPT = ("kind", "source", "topic", "category")


def _content_key(prefix: str, content: str) -> str:
    """Content-addressed key: the same fact added twice is one row, and the
    server's supersession does the rest for near-duplicates."""
    digest = hashlib.sha256(content.strip().encode("utf-8")).hexdigest()[:20]
    return f"{prefix}/{digest}"


class LoomMemoryStore:
    """Strands ``MemoryStore`` over a loom ``Agent``.

    ``add`` writes a ``memory.set`` with a content-addressed key and the
    metadata's short string values as tags. ``search`` runs ``memory.search``
    over this namespace alone and returns entries newest-ranked first; when
    loom abstains (no hit above the calibrated threshold) the store returns
    nothing rather than a low-similarity row, so the Memory Manager injects no
    context at all, and a hit below the threshold in a response that does not
    abstain is left out.

    Bound and ambient protection contributors are retained across calls. An
    application-supplied automatic context guards these calls; direct calls
    remain explicit and observe responses.

    ``search`` is a read the client makes on its own (``Agent.automatic_read``): it
    serves the memories this token kept or labelled as the client's
    ``automatic_per_item`` says (``loom.per_item``). An ``add`` kept outside the
    namespace, where ``search`` does not read it back, warns with
    ``loom.LoomKeptWriteWarning``.
    """

    def __init__(
        self,
        agent: Agent,
        *,
        memory_type: str = "semantic",
        tags: list[str] | None = None,
        max_search_results: int = 3,
        honour_abstain: bool = True,
        key_prefix: str = "strands",
        name: str = "loom",
        description: str = "Long-term memories in loom, searched by meaning with abstention",
    ) -> None:
        self._agent = agent
        bound = getattr(getattr(agent, "transport", None), "session_protection", None)
        self._protection = _CallbackProtection(bound)
        self._memory_type = memory_type
        self._tags = list(tags or [])
        self._honour_abstain = honour_abstain
        self._key_prefix = key_prefix.strip("/") or "strands"
        # MemoryStore protocol attributes read by the Memory Manager
        self.name = name
        self.description = description
        self.max_search_results = max_search_results
        self.writable = True
        self.extraction = None

    def _callback_scope(self) -> AbstractContextManager[None]:
        bound = getattr(getattr(self._agent, "transport", None), "session_protection", None)
        if automatic_roots():
            return self._protection.automatic(bound)
        return self._protection.observing(bound)

    async def add(self, content: str, metadata: dict[str, Any] | None = None) -> None:
        with self._callback_scope():
            content = (content or "").strip()
            if not content:
                return
            tags = list(self._tags)
            for k in _META_KEYS_KEPT:
                v = (metadata or {}).get(k)
                if isinstance(v, str) and v and len(v) <= 64:
                    tags.append(f"{k}:{v}")
            answer = await self._agent.memory.set(
                _content_key(self._key_prefix, content),
                content,
                memory_type=self._memory_type,
                tags=tags or None,
            )
            warn_kept(self, answer, self._agent.namespace)

    async def search(
        self, query: str, options: Mapping[str, Any] | None = None
    ) -> list[MemoryEntry]:
        with self._callback_scope():
            # Strands' SearchOptions TypedDict; the Memory Manager fills it per store
            top_k = int((options or {}).get("max_search_results") or self.max_search_results)
            body: dict[str, Any] = {
                "query": query,
                "top_k": top_k,
                "memory_type": self._memory_type,
                # Pinned: the stored clip with no ranking terms, whatever the namespace's
                # search defaults, and from a server a release behind too.
                "bodies": "full",
                "explain": False,
                # Pinned: this namespace alone, the one `add` warns against keeping outside.
                "namespace_scope": "this",
                # Pinned as the typed search pins them: rank fusion of both legs, and each
                # served row touched.
                "search_mode": "rrf",
                "auto_touch": True,
            }
            if self._tags:
                body["tags"] = self._tags
            result = _search_result(await self._agent.automatic_read("memory.search", body))
            hits = list(result)
            if self._honour_abstain:
                if result.abstain:
                    return []
                # A response that does not abstain can still carry rows below the
                # floor; honouring abstention drops them.
                hits = [hit for hit in hits if not hit.below_threshold]
            entries: list[MemoryEntry] = []
            # Derived rows may come back above the top_k slice: cut after filtering.
            for hit in hits[:top_k]:
                entries.append(
                    MemoryEntry(
                        content=hit.content_excerpt,
                        metadata={
                            "memory_key": hit.memory_key,
                            "memory_type": hit.memory_type,
                            "similarity": round(float(hit.similarity), 4),
                            "source": hit.source,
                            **({"valid_at": hit.valid_at} if hit.valid_at else {}),
                        },
                    )
                )
            return entries
