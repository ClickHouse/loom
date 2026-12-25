"""Loom as a Microsoft Agent Framework context provider.

``LoomContextProvider`` implements ``agent_framework.ContextProvider``, the
provider an ``Agent`` takes in ``context_providers=[...]``. Before each run it
adds the Loom memories that match the user's input to the run's instructions;
after the run it sends the turn's text to Loom, which extracts the facts::

    from agent_framework import Agent
    from loom import Agent as LoomAgent
    from loom.integrations.agent_framework import LoomContextProvider

    async with LoomAgent(org="acme", namespace="support") as loom_agent:
        agent = Agent(
            client=chat_client,
            instructions="You are a helpful assistant.",
            context_providers=[LoomContextProvider(loom_agent, user_id="alice")],
        )
        session = agent.create_session()
        await agent.run("I prefer aisle seats", session=session)

The agent keeps its own conversation history (its in-memory one, for a run given
a session and a client that does not store the conversation), and Loom holds the
memories across sessions. Install with ``pip install 'clickhouse-loom[agent-framework]'``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

try:
    from agent_framework import AgentSession, ContextProvider, Message, SessionContext
except ImportError as e:  # the framework is an optional extra
    raise ImportError(
        "loom.integrations.agent_framework needs agent-framework-core: "
        "pip install 'clickhouse-loom[agent-framework]'"
    ) from e

from loom.integrations._session_protection import _CallbackProtection
from loom.memory import _search_result
from loom.session_protection import require_automatic_allowed
from loom.sync import SyncAgent

if TYPE_CHECKING:
    from loom.agent import Agent

# The server's cap on the messages of one memory.set_from_messages call.
_MAX_MESSAGES = 400


class LoomContextProvider(ContextProvider):
    """Agent Framework ``ContextProvider`` over a Loom ``Agent``.

    ``before_run`` runs ``memory.search`` with the run's latest user message, as a
    read the client makes on its own (``Agent.automatic_read``: per-item rows come
    back as the client's ``automatic_per_item`` says, ``loom.per_item``), and adds
    the matches as instructions; ``after_run`` sends the user text of the
    run's new turn and the assistant text of its response to
    ``memory.set_from_messages``.
    The mapping is in ``docs/features/integrations/frameworks.md``
    (Microsoft Agent Framework). The framework awaits its providers, so the
    provider takes a ``loom.Agent``.

    Use one provider per conversation, bound to that conversation's logical
    session family. Native session ids label extracted turns; they do not select
    session protection. Constructor and callback contributors remain bound for
    the provider's lifetime, including after the client is rebound.
    """

    # Inside an AgentLoopMiddleware loop, the turn is sent once, when the loop ends: the
    # loop's own continue prompts are not the user's words.
    after_run_once_per_turn = True

    def __init__(
        self,
        agent: Agent,
        *,
        user_id: str | None = None,
        source_id: str = "loom",
        top_k: int = 5,
        honour_abstain: bool = True,
        defer: bool = True,
    ) -> None:
        if isinstance(agent, SyncAgent):
            raise TypeError(
                "LoomContextProvider needs a loom.Agent: Agent Framework awaits its providers"
            )
        if not 1 <= top_k <= 500:
            raise ValueError("top_k must be between 1 and 500, memory.search's bounds")
        if user_id is not None and (user_id in ("", "-") or user_id != user_id.strip()):
            raise ValueError(
                "user_id must name a Loom user without surrounding whitespace, or be None"
            )
        super().__init__(source_id)
        self._agent = agent
        self._protection = _CallbackProtection(agent.transport.session_protection)
        self._user_id = user_id
        self._top_k = top_k
        self._honour_abstain = honour_abstain
        self._defer = defer

    async def before_run(
        self,
        *,
        agent: Any,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        with self._protection.automatic(self._agent.transport.session_protection):
            asked = [m.text for m in _new_turn(context.input_messages) if m.role == "user"]
            query = next((text for text in reversed(asked) if text.strip()), "")
            if not query:
                return
            answer = await self._agent.automatic_read(
                "memory.search",
                {
                    "query": query,
                    "top_k": self._top_k,
                    # Read the namespace this provider writes to, whatever the deployment's
                    # default.
                    "namespace_scope": "this",
                    # Pinned: the stored clip with no ranking terms, whatever the namespace's
                    # search defaults, and from a server a release behind too.
                    "bodies": "full",
                    "explain": False,
                },
                user_id=self._user_id,
            )
            result = _search_result(answer)
            hits = list(result)
            if self._honour_abstain:
                if result.abstain:
                    return
                # A response that does not abstain can still carry rows below the floor.
                hits = [hit for hit in hits if not hit.below_threshold]
            # Derived rows may come back above the top_k slice: cut after filtering.
            lines = [f"{i}. {hit.content_excerpt}" for i, hit in enumerate(hits[: self._top_k], 1)]
            if lines:
                context.extend_instructions(
                    self.source_id, "Relevant memory content from Loom:\n" + "\n".join(lines)
                )

    async def after_run(
        self,
        *,
        agent: Any,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        with self._protection.automatic(self._agent.transport.session_protection):
            response = context.response
            # A user message in a response is a loop's own prompt, not the user's words.
            replies = [m for m in (response.messages if response else []) if m.role == "assistant"]
            messages = _texts([*_new_turn(context.input_messages), *replies])
            loom_session = _loom_session(self._user_id or "-", session.session_id)
            for start in range(0, len(messages), _MAX_MESSAGES):
                await self._agent.memory.set_from_messages(
                    messages[start : start + _MAX_MESSAGES],
                    user_id=self._user_id,
                    session_id=loom_session,
                    defer=self._defer,
                )
                require_automatic_allowed(self._agent.transport.session_protection)


def _new_turn(messages: Sequence[Message]) -> Sequence[Message]:
    """The input after its last assistant message: a caller that passes the whole
    conversation each run sends only its new turn to Loom."""
    last = max((i for i, m in enumerate(messages) if m.role == "assistant"), default=-1)
    return messages[last + 1 :]


def _texts(messages: Sequence[Message]) -> list[dict[str, object]]:
    """The user and assistant text of `messages`; tool calls and results are left out."""
    out: list[dict[str, object]] = []
    for message in messages:
        if message.role in ("user", "assistant") and message.text.strip():
            out.append({"role": message.role, "content": message.text})
    return out


def _loom_session(user_id: str, session_id: str) -> str:
    """The Loom session of an Agent Framework session: Loom files a turn's verbatim
    chunks by session alone, and a caller may choose its session ids."""
    pair = json.dumps([user_id, session_id])
    return f"maf-{hashlib.sha256(pair.encode()).hexdigest()[:20]}"
