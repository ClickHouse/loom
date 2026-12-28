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
from server.memory.domain.prompt_fence import NO_NONCE, fence, fence_label, new_nonce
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
        # rewrites a closing marker in it only under the block's own nonce, and then to
        # a shorter one.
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


def recent_turns_block(messages: list[dict[str, Any]]) -> str:
    """Render the caller's recent turns as one block, newest last, bounded
    per turn and in total (the oldest turns are dropped first). Empty when
    there are no turns with content."""
    turn_max = settings.memory_ask_recent_turn_max_chars
    block_max = settings.memory_ask_recent_block_max_chars
    turns: list[str] = []
    for m in messages[-settings.memory_ask_recent_max_turns :]:
        content = str((m or {}).get("content") or "").strip()
        if not content:
            continue
        if len(content) > turn_max:
            content = content[: turn_max - 13].rstrip() + " …[truncated]"
        role = str(m.get("role") or "user").strip() or "user"
        name = str(m.get("name") or "").strip()
        ts = str(m.get("timestamp") or "").strip()
        who = f"{role} {name}".strip()
        head = f"[{who} @ {ts}]" if ts else f"[{who}]"
        turns.append(f"{head} {content}")
    while turns and sum(len(t) + 1 for t in turns) > block_max:
        turns.pop(0)
    if not turns:
        return ""
    head = "RECENT TURNS (the conversation this question is part of; not memories):"
    return head + "\n" + "\n".join(turns)
