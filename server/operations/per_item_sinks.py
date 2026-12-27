"""The stores a content read can reach, each of which keeps per-item content to the reader
it was served to.

A request that served a per-item item carries the mirror mark (`request_work.mark_mirrored`),
and the transports answer such a call alone, so no other call of its batch writes after it.
What its own handler stores after its reads consults the mark first (`SINKS`, `SESSIONS`):
a cache entry, a miss record, the table its read receipts go to, an assistant answer's
record. A session's turns arrive in later calls (`SESSION_OPS`): each is session content,
which a client sends only while it keeps the session rule, so a session that saw a mirrored
answer sends nothing more (docs/architecture/document-sources.md, The session rule). The
stores of a later write (a run's outputs, an export) take its per-item reads through the
write's label, which keeps what it stores to the readers every item admits or to its writer
(docs/architecture/labels.md). Mirror readiness counts the two censuses
(`mirror_readiness`), and `tests/unit/test_per_item_sinks.py` reads each function named
here and fails on one whose body does not consult the mark.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class Store:
    """A store a content read's request writes, what it keeps of a marked request, and the
    function that checks the mark before it writes."""

    name: str
    reason: str
    # `module:function` or `module:Class.method`.
    where: str


SINKS: Final[tuple[Store, ...]] = (
    Store(
        "model response cache",
        "a marked request's completions are not kept",
        "server.llm.cache:CachedLLMClient._put",
    ),
    Store(
        "code answer cache",
        "a marked request's answer and abstain are not kept",
        "server.code.app.answers_cache:_remember",
    ),
    Store(
        "search misses",
        "a marked request records no miss",
        "server.knowledge.app.gaps:record_miss",
    ),
    Store(
        "read receipts",
        "a marked request's receipts go to the private table an operator alone reads",
        "server.memory.app.read_receipts:is_private_answer",
    ),
)

SESSIONS: Final[tuple[Store, ...]] = (
    Store(
        "assistant answer record",
        "an answer that read a mirror is private to its session and never recorded",
        "server.assistant.app.runtime:_record",
    ),
    Store(
        "assistant proven queries",
        "an answer that read a mirror keeps no statement",
        "server.assistant.app.runtime:_may_keep_proven",
    ),
)

# The ops that store a session's turns, each session content (`Operation.session_content`).
SESSION_OPS: Final[Mapping[str, str]] = {
    "conversation.append": "a conversation turn",
    "conversation.import": "a past conversation turn",
    "conversation.save_message": "a turn its user saved for search",
    "memory.set_from_messages": "memories extracted from a conversation's messages",
    "session.brief_save": "a session's brief",
    "working_memory.set": "a session's working memory",
    "working_memory.append": "a line of a session's working memory",
}
