"""Loom as an AutoGen ``Memory``.

``LoomMemory`` implements ``autogen_core.memory.Memory``, the protocol an
AutoGen ``AssistantAgent`` takes as ``memory=[...]``: once per turn, before
the agent's first model call, it asks the memory to ``update_context``, and
the memory adds the Loom memories that match the latest user message as a
system message::

    from autogen_agentchat.agents import AssistantAgent
    from autogen_core.memory import MemoryContent, MemoryMimeType
    from loom import Agent
    from loom.integrations.autogen import LoomMemory

    async with Agent(org="acme", namespace="support") as loom_agent:
        memory = LoomMemory(loom_agent, user_id="alice")
        await memory.add(
            MemoryContent(content="Alice prefers aisle seats", mime_type=MemoryMimeType.TEXT)
        )
        assistant = AssistantAgent("assistant", model_client=model_client, memory=[memory])

Identity and isolation come from the Loom agent. Install with
``pip install 'clickhouse-loom[autogen]' autogen-agentchat``.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

try:
    from autogen_core import CancellationToken
    from autogen_core.memory import (
        Memory,
        MemoryContent,
        MemoryMimeType,
        MemoryQueryResult,
        UpdateContextResult,
    )
    from autogen_core.model_context import ChatCompletionContext
    from autogen_core.models import SystemMessage, UserMessage
except ImportError as e:  # the framework is an optional extra
    raise ImportError(
        "loom.integrations.autogen needs autogen-core: pip install 'clickhouse-loom[autogen]'"
    ) from e

from loom.integrations._outside import awrite_from_outside
from loom.integrations._session_protection import _CallbackProtection
from loom.memory import MemorySearchResult, recall_body, search_result
from loom.session_protection import automatic_roots
from loom.sync import SyncAgent

if TYPE_CHECKING:
    from loom.agent import Agent


class LoomMemory(Memory):
    """AutoGen ``Memory`` over a Loom ``Agent``.

    ``add`` writes one ``memory.set`` under a key derived from the content
    (``<key_prefix>/<first 20 hex of sha256>``), so adding the same text twice
    is one memory; one refused because the agent's run read nothing in Loom and
    it declares nothing goes once more with ``labels=[]``. ``query`` and
    ``update_context`` run ``memory.search`` of the namespace it writes to; with
    ``honour_abstain`` they leave out memories below Loom's floor and return
    nothing when Loom abstains. ``clear`` raises: Loom deletes a memory only when
    its key is named (``memory.delete``) or through erasure. ``add`` keeps the
    text, not ``metadata`` or ``mime_type``. AutoGen awaits its memory, so the
    adapter takes a ``loom.Agent``.

    Use one memory instance per conversation's application-owned session family.
    Constructor and callback contributors remain bound across client rebinding.
    Context assembly is automatic; direct ``query`` and ``add`` stay explicit
    unless their caller owns automatic work. Native user and session ids do not
    select protection. ``update_context`` sends its search as a read the client
    makes on its own (``Agent.automatic_read``), and so does a direct ``query`` whose
    caller owns automatic work; any other ``query`` is sent as the caller's own read.
    """

    def __init__(
        self,
        agent: Agent,
        *,
        user_id: str | None = None,
        tags: list[str] | None = None,
        top_k: int = 5,
        honour_abstain: bool = True,
        key_prefix: str = "autogen",
    ) -> None:
        if isinstance(agent, SyncAgent):
            raise TypeError("LoomMemory needs a loom.Agent: AutoGen awaits its memory")
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        self._agent = agent
        self._protection = _CallbackProtection(agent.transport.session_protection)
        self._user_id = user_id
        self._tags = list(tags or [])
        self._top_k = top_k
        self._honour_abstain = honour_abstain
        self._key_prefix = key_prefix.strip("/") or "autogen"

    async def add(
        self, content: MemoryContent, cancellation_token: CancellationToken | None = None
    ) -> None:
        scope = self._protection.automatic if automatic_roots() else self._protection.observing
        with scope(self._agent.transport.session_protection):
            text = _text(content).strip()
            if not text:
                return
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
            await awrite_from_outside(
                self._agent.memory.set,
                f"{self._key_prefix}/{digest}",
                text,
                tags=self._tags or None,
                user_id=self._user_id,
                wait_for_verdict=True,  # a query right after the add finds the memory
            )

    async def query(
        self,
        query: str | MemoryContent,
        cancellation_token: CancellationToken | None = None,
        **kwargs: Any,
    ) -> MemoryQueryResult:
        """The memories that match ``query``: a read its caller asked for, sent as a
        plain ``call``, unless the caller owns automatic work, which makes it the
        client's own read, as ``update_context``'s search is."""
        automatic = bool(automatic_roots())
        scope = self._protection.automatic if automatic else self._protection.observing
        with scope(self._agent.transport.session_protection):
            text = query if isinstance(query, str) else _text(query)
            if automatic:
                return await self._automatic_query(text, kwargs.get("top_k"))
            if not text.strip():
                return MemoryQueryResult(results=[])
            top_k = self._window(kwargs.get("top_k"))
            answer = await self._agent.call(
                "memory.search", self._body(text, top_k), user_id=self._user_id
            )
            return self._results(search_result(answer), top_k)

    async def update_context(self, model_context: ChatCompletionContext) -> UpdateContextResult:
        """Add the memories that match the latest user message as a system message,
        read as the client's own read (``Agent.automatic_read``): per-item rows come
        back as the client's ``automatic_per_item`` says (``loom.per_item``)."""
        with self._protection.automatic(self._agent.transport.session_protection):
            messages = await model_context.get_messages()
            latest = next((m for m in reversed(messages) if isinstance(m, UserMessage)), None)
            memories = await self._automatic_query(_user_text(latest) if latest else "")
            if memories.results:
                # query returns text; MemoryContent.content is typed to allow bytes too.
                lines = "\n".join(
                    f"{i}. {str(m.content)}" for i, m in enumerate(memories.results, 1)
                )
                await model_context.add_message(
                    SystemMessage(content=f"\nRelevant memory content from Loom:\n{lines}\n")
                )
            return UpdateContextResult(memories=memories)

    async def _automatic_query(self, text: str, top_k: Any = None) -> MemoryQueryResult:
        if not text.strip():
            return MemoryQueryResult(results=[])
        top_k = self._window(top_k)
        answer = await self._agent.automatic_read(
            "memory.search", self._body(text, top_k), user_id=self._user_id
        )
        return self._results(search_result(answer), top_k)

    def _window(self, top_k: Any = None) -> int:
        """``top_k``, or the memory's own when None, within memory.search's bounds."""
        return min(max(int(self._top_k if top_k is None else top_k), 1), 500)

    def _body(self, text: str, top_k: int) -> dict[str, Any]:
        """The ``memory.search`` body ``query`` and ``update_context`` send."""
        # Read the namespace this memory writes to, whatever the deployment's default.
        return recall_body(text, top_k=top_k, tags=self._tags, namespace_scope="this")

    def _results(self, result: MemorySearchResult, top_k: int) -> MemoryQueryResult:
        hits = list(result)
        if self._honour_abstain:
            if result.abstain:
                return MemoryQueryResult(results=[])
            # A response that does not abstain can still carry rows below the floor.
            hits = [hit for hit in hits if not hit.below_threshold]
        return MemoryQueryResult(
            results=[
                MemoryContent(
                    content=hit.content_excerpt,
                    mime_type=MemoryMimeType.TEXT,
                    metadata={
                        "memory_key": hit.memory_key,
                        "memory_type": hit.memory_type,
                        "similarity": hit.similarity,
                        "source": hit.source,
                        **({"valid_at": hit.valid_at} if hit.valid_at else {}),
                    },
                )
                # Derived rows may come back above the top_k slice: cut after filtering.
                for hit in hits[:top_k]
            ]
        )

    async def clear(self) -> None:
        raise NotImplementedError(
            "LoomMemory does not clear: delete a memory by key with memory.delete, "
            "or a user's memories through Loom's erasure"
        )

    async def close(self) -> None:
        """The Loom agent belongs to the caller, who closes it."""


def _text(content: MemoryContent) -> str:
    if isinstance(content.content, str):
        return content.content
    if isinstance(content.content, dict):
        return json.dumps(content.content, ensure_ascii=False, sort_keys=True)
    raise TypeError(f"LoomMemory stores text and JSON, not {type(content.content).__name__}")


def _user_text(message: UserMessage) -> str:
    """A user message's text; a multimodal message keeps its text parts."""
    if isinstance(message.content, str):
        return message.content
    return " ".join(part for part in message.content if isinstance(part, str))
