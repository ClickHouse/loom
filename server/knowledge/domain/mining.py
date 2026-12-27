"""Which sources mine decisions from their documents, and when a document is mined
(docs/features/knowledge.md#mining-decisions). Pure: no I/O.

A source mines when it is eligible and its switch is on. Eligible: an active source whose
documents are stored in its namespace and shown to every reader of it, native
(`sources.served`) or assigned to a worker subject (a mapped, table or push source
included), and not rolling, since a decision would outlive a rolling source's copy. A
mirrored copy is shown only to the readers its list admits and a decision row to every
reader of the namespace, so no mirrored source mines. A native source's switch is its
row's `mine_decisions`; an assigned source's is `mine_decisions` in its controls row's
mining options, since every assignment rewrites its registration row's options: absent
reads off.

The `decision_mining` worker mines a source's documents newest said time first. A thread
(a chat, an issue or an email thread) waits the quiet period after its last message, so
a conversation still going is mined once it settles; a machine-authored document is never
mined.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.ifc import machine_authored as machine_author
from server.knowledge.domain import rolling
from server.knowledge.domain.recording_copies import SUMMARY_FORMAT
from server.knowledge.domain.source_controls import mining_switch
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    KnowledgeSource,
    is_assigned,
    served,
)
from server.memory.domain import lineage

# The migration that creates loom.decision_mining: the worker mines, and an update writes
# an assigned source's switch, only once every live process runs it, since an older one
# mines in its sync pass and its controls write drops the mining options
# (schemas/migrations/484_decision_mining.sql).
DECISION_MINING_MIGRATION: Final = 484
# The origins whose documents are threads that wait the quiet period.
THREAD_ORIGINS: Final = frozenset({"chat", "email", "issue"})
# The `ingested_format` of a document the store wrote from another one: a meeting's
# summary is a machine-written account of a transcript that is mined itself.
MACHINE_FORMATS: Final = frozenset({SUMMARY_FORMAT})
NOT_SHOWN_TO_ALL: Final = (
    "Decisions are mined only from a source shown to every reader of its namespace."
)
ROLLING_NOT_MINED: Final = (
    "mine_decisions: a rolling Drive source's copies are derived again within its "
    "rolling_days window and a decision would outlive them, so its documents are not mined"
)
# A document that waits at its revision (its chunks are not searchable yet, its channel's
# notice is pending, or its own label cannot be stored or read yet) is chosen again after
# a wait that doubles from the first to the last.
FIRST_WAIT_S: Final = 60  # not a setting: an embedding lag is seconds to minutes
LAST_WAIT_S: Final = 1800  # not a setting: a backfill lag may take hours


def refusal(src: KnowledgeSource) -> str:
    """Why `src`'s documents are never mined, as an update that turns mining on is refused;
    '' when they may be. Judged on the source's kind and access, whatever its switch."""
    if served(src):
        return ROLLING_NOT_MINED if rolling.rolling_of(src) is not None else ""
    if is_assigned(src) and src.access == NAMESPACE_ACCESS:
        return ""
    return NOT_SHOWN_TO_ALL


def eligible(src: KnowledgeSource) -> bool:
    """Whether `src` may mine: an active source `refusal` does not refuse."""
    return src.active and not refusal(src)


def switch_of(src: KnowledgeSource, mining_json: str) -> bool:
    """Whether mining is turned on for `src`: a native source's row option, an assigned
    source's controls option (`mining_json`, as stored; off when absent or unreadable).
    Off for any other source."""
    if served(src):
        return src.mine_decisions
    if is_assigned(src):
        return mining_switch(mining_json)
    return False


def mines(src: KnowledgeSource, mining_json: str) -> bool:
    """Whether the mining worker mines `src`'s documents: eligible, and switched on.
    `mining_json` is the source's stored mining options (`Controls.mining_json`), which
    only an assigned source reads."""
    return eligible(src) and switch_of(src, mining_json)


def served_mines(src: KnowledgeSource) -> bool:
    """`mines` for a caller that reads no controls: whether `src` is a source this build
    serves (`sources.served`) that mines, by its row's switch. False for an assigned
    source, whose switch is in its controls: a caller that may hold one calls `mines`."""
    return served(src) and eligible(src) and src.mine_decisions


def origin_of_doc(md: Mapping[str, Any]) -> str:
    """Where a document's words were said (`lineage.origin_of`, every origin told apart):
    `meeting`, `chat`, `email`, `issue` or `document`."""
    return lineage.origin_of(md, widened=True)


def ripe_at(said_at: datetime, origin: str, quiet_s: int) -> datetime:
    """When a document said at `said_at` may be mined: a thread once `quiet_s` passed
    since its last message, anything else at once."""
    return said_at + timedelta(seconds=quiet_s) if origin in THREAD_ORIGINS else said_at


def machine_authored(meta: Mapping[str, Any]) -> bool:
    """Whether a document's text was written by a machine: its author kind is a bot's or
    an agent's, or it is a summary the store wrote from another document
    (`MACHINE_FORMATS`), which `lineage.item_type_of` reads as an ordinary document."""
    return machine_author(str(meta.get("author_kind") or "")) or (
        meta.get("ingested_format") in MACHINE_FORMATS
    )


def mined_revision(head: Mapping[str, Any]) -> str:
    """The revision a document is mined at: its source revision, with the hash of its text
    when its metadata records one (`text_sha256`: a page store's page and a folder's
    native document), since such a copy can be written again at the same revision with
    other text."""
    text = str(head.get("text_sha256") or "")
    revision = str(head.get("source_revision") or "")
    return f"{revision}@{text}" if text else revision


def said_at_of(
    meta: Mapping[str, Any], last_said: datetime | None, written_at: datetime
) -> datetime:
    """When a document was last said: its last message's time (`last_said`, from its
    turn map), else its item time, else its creation time, else `written_at`."""
    return (
        last_said
        or lineage.item_time_of(meta)
        or lineage.time_at(meta, "source_created_at")
        or written_at
    )


def wait_s(waits: int) -> int:
    """The wait before a document that already waited `waits` times at its revision is
    chosen again."""
    return min(FIRST_WAIT_S << min(waits, 16), LAST_WAIT_S)
