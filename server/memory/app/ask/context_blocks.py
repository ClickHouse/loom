"""The per-ask context blocks the synthesizer reads beside the window: knowledge
passages and the caller's recent turns."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Final

from server.knowledge.app.source_corpus import LostCorpus
from server.knowledge.app.source_passages import CheckedPassages, collect
from server.llm.cache import bypass
from server.memory.app.ask.source_context import PreparedKnowledge, prepare_knowledge
from server.memory.domain.prompt_fence import (
    NO_NONCE,
    fence,
    fence_label,
    new_nonce,
    printed_key,
    turn_role,
)
from server.observability import degradations
from server.observability.genai import current_stage, llm_stage
from server.settings import settings

logger = logging.getLogger(__name__)

# A title names its passage and is not its text: the block prints this many characters of it.
_TITLE_CHARS: Final = 200
# What `knowledge_block` puts between two passages.
_PASSAGE_BREAK: Final = "\n\n"


def _passage(label: str, body: str, nonce: str) -> str:
    """One passage of the knowledge block: its head, then its text between a memory's
    markers (`prompt_fence.fence`), whose label is the head's, cut where a label ends."""
    return f"[{label}] {fence(label, body, nonce)}"


def knowledge_block(hits: list[Any]) -> tuple[str, list[Any]]:
    """Render knowledge.search hits as one labelled block, each passage
    bounded, the block bounded (lowest-ranked dropped first), with the hits whose
    passage the block holds, in order: a passage cut to its bound is held, a hit with
    no content, one larger than the block's bound and one dropped at that bound are
    not. Empty when there are no hits with content.

    A passage's text, its title or section and its source address are text a document's
    writer chose. The text is fenced under the passage's head as a memory's is in the
    window, whatever class the passage names, the first `_TITLE_CHARS` characters of its
    title or section on the first line inside the fence, and the head prints the address
    by the fence's label rule (`prompt_fence.fence_label`) and the chunk index, an
    integer. A passage is cut to its bound before it is fenced, and the block's bound,
    which counts each passage with its head and markers and the break between two
    passages, drops a passage whole, so no bound cuts a marker. A passage that alone is
    larger than the block's bound fits beside no other: it is left out wherever it
    ranks, so it cannot empty the block of the passages that fit. The nonce is drawn
    from the passages the block keeps, so the same passages render the same block."""
    passage_max = settings.memory_ask_knowledge_passage_max_chars
    block_max = settings.memory_ask_knowledge_block_max_chars
    # A collection's search reads the collections inside it, where two documents can share
    # a uri: hits from several namespaces name theirs.
    spans = len({str(getattr(h, "namespace", "") or "") for h in hits}) > 1
    passages: list[tuple[str, str]] = []
    sizes: list[int] = []
    kept: list[Any] = []
    for h in hits:
        content = str(getattr(h, "content", "") or "").strip()
        if not content:
            continue
        if len(content) > passage_max:
            content = content[: passage_max - 13].rstrip() + " …[truncated]"
        src = str(getattr(h, "source_uri", "") or "document")
        idx = getattr(h, "chunk_idx", 0)
        title = str(getattr(h, "title", "") or getattr(h, "section", "") or "").strip()
        title = title[:_TITLE_CHARS]
        namespace = str(getattr(h, "namespace", "") or "")
        place = f"{namespace}/" if spans and namespace else ""
        label = f"knowledge:{fence_label(f'{place}{src}')}#{idx}"
        body = f"{title}\n{content}" if title else content
        # The markers are measured around no text and the text counts whole: the fence
        # rewrites only text shaped like a marker in it, to a shorter one.
        size = len(_passage(label, "", NO_NONCE)) + len(body)
        if size > block_max:
            continue  # it fits beside no other passage, and the ones after it may fit
        passages.append((label, body))
        sizes.append(size)
        kept.append(h)
    # The block prints a break between two passages and none after the last.
    while sum(sizes[: len(passages)]) + len(_PASSAGE_BREAK) * (len(passages) - 1) > block_max:
        passages.pop()
    if not passages:
        return "", []
    nonce = new_nonce(*(f"{label}\x00{body}" for label, body in passages))
    heading = "KNOWLEDGE PASSAGES (documents this namespace holds; not memories):\n"
    text = heading + _PASSAGE_BREAK.join(_passage(label, body, nonce) for label, body in passages)
    return text, kept[: len(passages)]


@dataclass(frozen=True)
class AskBlock:
    """The knowledge block one generation is called with: its text, the count of hits
    it was rendered from (0 for an empty block), and the hits whose passage the text
    holds, which a read receipt names."""

    text: str = ""
    hits: int = 0
    passages: tuple[Any, ...] = ()


@dataclass
class AskKnowledge:
    passages: CheckedPassages | None = None

    @property
    def mirrored(self) -> bool:
        return self.passages is not None and self.passages.mirrored

    def fresh(self) -> bool:
        return self.passages is None or self.passages.fresh()

    @staticmethod
    def _render(hits: list[Any]) -> AskBlock:
        text, kept = knowledge_block(hits)
        return AskBlock(text, len(hits) if text else 0, tuple(kept))

    async def current(self) -> AskBlock:
        if self.passages is None:
            return AskBlock()
        hits = await self.passages.current()
        if not self.passages.fresh():
            hits = await self.passages.ordinary()
        return self._render(hits)

    async def require(self) -> None:
        if self.passages is not None:
            await self.passages.current()
            if self.passages.lost or not self.passages.fresh():
                raise LostCorpus()

    async def ordinary(self) -> AskBlock:
        if self.passages is None:
            return AskBlock()
        return self._render(await self.passages.ordinary())


@dataclass(frozen=True)
class CheckedAskLLM:
    """A client whose calls recheck the knowledge passages they hand the model; with
    `rolling` (a passage may be a rolling source's copy) each call skips the response
    cache, so no answer derived from the copy outlives the request there."""

    client: Any
    knowledge: AskKnowledge
    rolling: bool = False

    @property
    def model(self) -> str:
        return str(getattr(self.client, "model", "") or "")

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        await self.knowledge.require()
        # The synthesis tier owns the stage; access renewal must not rename it.
        with llm_stage(current_stage()), bypass() if self.rolling else nullcontext():
            result = await self.client.complete(*args, **kwargs)
        await self.knowledge.require()
        return result


async def knowledge_passages(
    search_input: Any,
    question: str,
    *,
    enabled: bool | None = None,
    prepared: PreparedKnowledge | None = None,
) -> AskKnowledge:
    """Retain the selected search proofs and both complete ordinary widths."""
    if enabled is False:
        return AskKnowledge()
    try:
        if prepared is None:
            prepared = await prepare_knowledge(search_input, question, enabled=enabled)
        if prepared.request is None:
            return AskKnowledge()
        passages = await collect(
            prepared.request, prepared.plan, str(getattr(search_input, "agent", "") or "")
        )
        return AskKnowledge(passages)
    except LostCorpus:
        raise
    except Exception as err:  # noqa: BLE001 — an unavailable additive plane contributes no passages
        degradations.partial("memory.ask", "knowledge_dropped", err)
        logger.warning("knowledge plane on ask unavailable")
        return AskKnowledge()


# The label a recent turn's words are fenced under: a turn has no key. The label shares
# the key space of memory keys: a memory's key is any string, so a memory keyed
# `recent_turn` opens under the same label, and the block's heading over the turns says
# what they are.
_RECENT_TURN_LABEL: Final = "recent_turn"


def _recent_turn(head: str, content: str, nonce: str) -> str:
    """One turn of the recent-turns block: its head, then its words between a memory's
    markers (`prompt_fence.fence`)."""
    return f"{head} {fence(_RECENT_TURN_LABEL, content, nonce)}"


def recent_turns_block(messages: list[dict[str, Any]]) -> str:
    """Render the caller's recent turns as one block, newest last, bounded
    per turn and in total (the oldest turns are dropped first). Empty when
    there are no turns with content.

    A turn's words, its role, its speaker's name and its time are text the request
    carries of a conversation, where an assistant's or a tool's turn can repeat text
    from anywhere. The words are fenced as a memory's text is in the window, and the head
    stands outside the fence: the role is named from a closed set
    (`prompt_fence.turn_role`), and the name and the time print by the fence's label rule
    (`prompt_fence.printed_key`). A turn's words are cut to their bound before they are
    fenced, and the block's bound, which counts each turn with its head, its markers and
    its line break, drops a turn whole, so no bound cuts a marker. The nonce is drawn
    from the turns the block keeps, so the same turns render the same block."""
    turn_max = settings.memory_ask_recent_turn_max_chars
    block_max = settings.memory_ask_recent_block_max_chars
    turns: list[tuple[str, str]] = []
    for m in messages[-settings.memory_ask_recent_max_turns :]:
        content = str((m or {}).get("content") or "").strip()
        if not content:
            continue
        if len(content) > turn_max:
            content = content[: turn_max - 13].rstrip() + " …[truncated]"
        role = turn_role(str(m.get("role") or "user").strip() or "user")
        name = printed_key(str(m.get("name") or "").strip())
        ts = printed_key(str(m.get("timestamp") or "").strip())
        who = f"{role} {name}".strip()
        turns.append((f"[{who} @ {ts}]" if ts else f"[{who}]", content))
    # The markers are measured around no words and the words count whole: the fence
    # rewrites only text shaped like a marker in them, to a shorter one.
    sizes = [len(_recent_turn(head, "", NO_NONCE)) + len(content) + 1 for head, content in turns]
    while turns and sum(sizes[-len(turns) :]) > block_max:
        turns.pop(0)
    if not turns:
        return ""
    nonce = new_nonce(*(f"{head}\x00{content}" for head, content in turns))
    heading = "RECENT TURNS (the conversation this question is part of; not memories):"
    return "\n".join([heading, *(_recent_turn(head, content, nonce) for head, content in turns)])
