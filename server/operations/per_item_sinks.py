"""The stores of a content read's request that keep nothing of a request that served a
per-item item, and the session stores, as mirror readiness counts them.

A request that served a per-item item carries the mirror mark (`request_work.mark_mirrored`),
and the transports answer such a call alone, so no other call of its batch writes after it.
Each store listed here consults the mark before it writes (`SINKS`, `SESSIONS`): a cache
entry, a miss record, the table its read receipts go to, an answer's precedent, an
assistant answer's record, a conversation's turn. A conversation's turns arrive in later
calls, each stored with the per-item outcome of the reads that attribute it
(`labels.turn_label`): a turn drawn from a per-item read is kept for its reader, or stored
for the readers every item admits, never for a shared conversation's other readers. The
other session content arrives in later calls too (`SESSION_OPS`), which a client sends only
while it keeps the session rule, so a session that saw a mirrored answer sends nothing more
(docs/architecture/document-sources.md, The session rule). The stores of a later write (a
run's outputs) take its per-item reads through the write's label, which keeps what it
stores to the readers every item admits or to its writer (docs/architecture/labels.md).
An export op reads no mirror, and stores nothing of what it reads inside its own request
(`EXPORTS`); one that lists an audit row under an admitted item marks its request
(`audit_label`), which then keeps no payload. `tests/unit/test_per_item_sinks.py` reads
each function named here and fails on one whose body does not consult the mark, and on
an export op's handler module that marks a request or reads through any other module
that does; `mirror_readiness` finds each in the build.

Data only: no import of the stores it names.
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
        "memory answer precedents",
        "a marked request's answer is stored as no precedent",
        "server.memory.app.ask.pipeline:ask",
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
    Store(
        "conversation turns",
        "conversation.append, conversation.import and conversation.save_message store a turn "
        "with the per-item outcome of its reads, and refuse one of a marked request that "
        "they attribute to no item",
        "server.memory.app.labels:turn_label",
    ),
)

# The other ops that store a session's content, each session content
# (`Operation.session_content`).
SESSION_OPS: Final[Mapping[str, str]] = {
    "memory.set_from_messages": "memories extracted from a conversation's messages",
    "session.brief_save": "a session's brief",
    "working_memory.set": "a session's working memory",
    "working_memory.append": "a line of a session's working memory",
}

# Each export op, with what its request stores: none reads a mirror (no scope reaches one).
# Only an audit row listed under an item its caller is admitted to marks the request.
EXPORTS: Final[Mapping[str, str]] = {
    "compliance.export": "answers the pack's plan; the pack streams from its own route",
    "erasure.export": "answers a scope's records page by page; its audit row holds counts",
    "instance.export": "stores a queued transfer naming orgs and namespaces, no content",
    "memory.export_evidence": "answers memory rows by the bulk rule and stores nothing",
    "namespace.export_ontology": "answers the namespace's ontology and stores nothing",
    "namespace.snapshot": "stores the snapshot's counts; its rows go to the caller alone",
    "org.export_ontology": "answers the org layer's ontology and stores nothing",
}
