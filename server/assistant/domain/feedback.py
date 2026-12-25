"""Labels on an assistant answer's run, and the record they rest on: what a finished
answer leaves (its text's hash, the namespaces it read, the items it cited, its
audience), who labels it and with what. Pure: the store builds the rows, the app layer
decides who may label (docs/architecture/assistant.md, "Answer feedback")."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from server.core.principals import EVERYONE, PUBLIC

AnswerLabel = Literal["correct", "partly_correct", "wrong", "unsure", "retracted"]
LabelerKind = Literal["person", "automation"]
# An answer's run id, as the native runtime names it (`agent.State.run_id`).
RUN_ID_PATTERN: Final = r"^assistant-[0-9a-f]{32}$"
MAX_CITED_ITEMS: Final = 64  # not a setting: bounds one answer row's array
MAX_NOTE_CHARS: Final = 8000  # the wire bound: the most answer_feedback_note_chars allows
EPOCH: Final = datetime(1970, 1, 1)  # closed_at of an open label
# A person's labels that credit the items the answer cited: their word that it is right.
CREDITING_LABELS: Final = frozenset({"correct", "partly_correct"})


@dataclass(frozen=True, slots=True)
class CitedItem:
    """One memory or document an answer cited that one of its reads verified."""

    kind: Literal["document", "memory"]
    namespace: str
    item_key: str  # memory key, or document source URI
    version: int  # memory version, or document revision; 0 unknown
    chunk_idx: int  # -1 for a whole item or a memory
    verified: bool
    doc_id: str = ""  # the copy knowledge.get served; '' when found by search only
    # The citation carried a quote the item holds: verified when the answer completed, and
    # what the answer's citation credits take. Not stored on the answer row.
    quoted: bool = False

    def as_tuple(self) -> tuple[str, str, str, int, int, int, str]:
        """The stored tuple, in the column's field order."""
        return (
            self.kind,
            self.namespace,
            self.item_key,
            self.version,
            self.chunk_idx,
            int(self.verified),
            self.doc_id,
        )


@dataclass(frozen=True, slots=True)
class FinishedAnswer:
    """What an answer that ended leaves to be recorded."""

    org: str
    home: str
    run_id: str
    answer_sha256: str
    namespaces_read: tuple[str, ...]  # home first
    citations: tuple[CitedItem, ...]  # at most MAX_CITED_ITEMS
    audience: str  # the audience principal; '' when it read as the asker


@dataclass(frozen=True, slots=True)
class AnswerRecord:
    """An answer row as stored: what a label is checked against and copies."""

    org: str
    home: str
    run_id: str
    answered_at: datetime
    answer_sha256: str
    namespaces_read: tuple[str, ...]
    citations: tuple[CitedItem, ...]
    audience: str
    user_id: str
    actor: str
    retention_days: int


def answer_digest(text: str) -> str:
    """SHA-256 hex of the answer text as streamed (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def audience_admits(audience: str, principals: frozenset[str]) -> bool:
    """Whether a caller holding `principals` is in `audience`. '' admits nobody (the
    answer read as its asker); `everyone` and `public` admit any caller of the org;
    `group:G` and `user:S` admit a caller holding that principal."""
    if not audience:
        return False
    return audience in (EVERYONE, PUBLIC) or audience in principals
