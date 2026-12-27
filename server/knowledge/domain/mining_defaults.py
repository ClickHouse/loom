"""Whether a new source mines decisions when its add or its first assignment sends no
switch, and the reason its switch holds (docs/features/knowledge.md#a-new-sources-mining-default).
Pure: no I/O.

Each source's documents are mined as one origin: a meeting source's as `meeting`, the
chat kind's as `chat`, a tracker's as `issue` and any other native kind's as `document`;
a source assigned to a worker subject (a mapped, table or push source included) as its
declared shape names, a mail source's as `email`. A new source mines by default only when
its origin is one the deployment lists (`knowledge_mine_decisions_default_origins`): the
origins whose decision quality check passed. A switch sent with the add or the
assignment is stored as sent, and a source whose documents are never mined takes no
default. The reason is stored with the source's mining options, so the source card and
`loom knowledge source inspect` say why the switch holds.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core.read_envelope import Applied
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.sources import CHAT_KIND, WORKER_KIND

# Why a source's switch holds: its origin is listed (on) or not (off), or an admin set it.
ORIGIN_LISTED: Final = "origin_listed"
ORIGIN_NOT_LISTED: Final = "origin_not_listed"
SET_BY_ADMIN: Final = "set_by_admin"
DEFAULT_REASONS: Final = (ORIGIN_LISTED, ORIGIN_NOT_LISTED, SET_BY_ADMIN)
# The key of a source's mining options (`Controls.mining_json`) the reason is stored under.
REASON_KEY: Final = "default_reason"
# The setting that lists the origins mined by default, as an answer's `applied` names it.
SETTING: Final = "knowledge_mine_decisions_default_origins"
DOCUMENT: Final = "document"
# The origin of each native kind's documents; any other kind's are documents.
KIND_ORIGINS: Final[Mapping[str, str]] = {
    "recording": "meeting",
    CHAT_KIND: "chat",
    "linear": "issue",
    "github": "issue",
}
# The origin of a worker source's documents by the shape it declares; none is documents.
SHAPE_ORIGINS: Final[Mapping[str, str]] = {EMAIL_SHAPE: "email"}


def source_origin(kind: str, shape: str | None = None) -> str:
    """The origin a source of `kind` is mined as: a worker source's by its declared
    `shape`, any other's by its kind."""
    if kind == WORKER_KIND:
        return SHAPE_ORIGINS.get(shape or "", DOCUMENT)
    return KIND_ORIGINS.get(kind, DOCUMENT)


@dataclass(frozen=True, slots=True)
class Choice:
    """A new source's switch, the reason stored with it ('' for none) and whether the
    server chose it (`defaulted`), which the answer's `applied` reports."""

    on: bool
    reason: str
    defaulted: bool = False


def choose(origin: str, sent: bool | None, *, refused: bool, listed: Collection[str]) -> Choice:
    """The switch a new source of `origin` stores: `sent` as sent, set by an admin; with
    none sent, off for a source whose documents are never mined (`refused`), and else on
    exactly when `listed` holds its origin."""
    if sent is not None:
        return Choice(sent, SET_BY_ADMIN)
    if refused:
        return Choice(False, "")
    on = origin in listed
    return Choice(on, ORIGIN_LISTED if on else ORIGIN_NOT_LISTED, defaulted=True)


def applied(choice: Choice) -> list[Applied]:
    """An answer's `applied` for the switch a new source took: its default, when the call
    sent none and the server chose it."""
    if not choice.defaulted:
        return []
    return [
        Applied(
            field="mine_decisions",
            requested=None,
            served=choice.on,
            setting=SETTING,
            reason="default",
        )
    ]


def reason_options(choice: Choice) -> dict[str, str]:
    """The mining options a new native source stores for `choice`, whose switch is its
    row's: the reason the switch holds."""
    return {REASON_KEY: choice.reason}


def switch_options(choice: Choice) -> dict[str, bool | str]:
    """The mining options that hold `choice` on a source whose switch lives there (one
    assigned to a worker subject): the switch, and the reason it holds."""
    return {"mine_decisions": choice.on, REASON_KEY: choice.reason}


def admin_switch(on: bool) -> dict[str, bool | str]:
    """The mining options an admin's sent switch sets on a source whose switch lives
    there: `switch_options` with the reason that it is theirs."""
    return switch_options(Choice(on, SET_BY_ADMIN))


def stored_reason(options: Mapping[str, Any]) -> str:
    """The reason a source's decoded mining options (`source_controls.mining_options`)
    record; '' for none, or one this build does not know."""
    reason = options.get(REASON_KEY)
    return reason if reason in DEFAULT_REASONS else ""


def shown_reason(reason: str, on: bool) -> str:
    """Why a source's switch holds, from its stored `reason`: a default whose value the
    switch no longer has was changed by an admin since, on a native source, whose switch
    lives apart from the reason."""
    if (reason == ORIGIN_LISTED and not on) or (reason == ORIGIN_NOT_LISTED and on):
        return SET_BY_ADMIN
    return reason
