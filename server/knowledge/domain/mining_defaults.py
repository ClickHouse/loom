"""Whether a new source mines decisions when its add or its first assignment sends no
switch, and the reason its switch holds (docs/features/knowledge.md#a-new-sources-mining-default).
Pure: no I/O.

Each source's documents are mined as one origin: a meeting source's as `meeting`, the
chat kind's as `chat`, a tracker's as `issue` and any other native kind's as `document`;
a source assigned to a worker subject (a mapped, table or push source included) as its
declared shape names, a mail source's as `email`. A new source mines by default only when
its origin is one the deployment lists (`knowledge_mine_decisions_default_origins`): the
origins whose decision quality check passed. A rolling source defaults off whatever its
origin: its decisions are removed with its window, so turning it on is an admin's act. A
native source's window is known at its add (`rolling.rolling_of`); a worker-fed source's
comes from its terms in force once its worker declared them, so its default stands until
a window bounds its copies, and then holds the switch off until an admin sets it
(`mining.window_holds`). A switch sent with the add or the assignment is stored as sent, set
by an admin unless it is the default, a later one is set by an admin unless the source
holds it already and no window holds it off, and a source whose documents are never mined
takes no default. The reason is stored with the source's mining options, so the source
card and `loom knowledge source inspect` say why the switch holds.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core.read_envelope import Applied
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.sources import CHAT_KIND, WORKER_KIND

# Why a source's switch holds: its origin is listed (on) or not (off), it is rolling (off),
# or an admin set it.
ORIGIN_LISTED: Final = "origin_listed"
ORIGIN_NOT_LISTED: Final = "origin_not_listed"
ROLLING: Final = "rolling"
SET_BY_ADMIN: Final = "set_by_admin"
DEFAULT_REASONS: Final = (ORIGIN_LISTED, ORIGIN_NOT_LISTED, ROLLING, SET_BY_ADMIN)
# The reasons that say the origin's default holds the switch.
_BY_ORIGIN: Final = (ORIGIN_LISTED, ORIGIN_NOT_LISTED)
# The key of a source's mining options (`Controls.mining_json`) the reason is stored under.
REASON_KEY: Final = "default_reason"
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


def listed_origins(raw: str) -> frozenset[str]:
    """The origins `knowledge_mine_decisions_default_origins` (`raw`, comma-separated)
    lists."""
    return frozenset(o for o in (part.strip() for part in raw.split(",")) if o)


@dataclass(frozen=True, slots=True)
class Choice:
    """A new source's switch, the reason stored with it ('' for none) and the switch its
    call sent (`sent`, None for none)."""

    on: bool
    reason: str
    sent: bool | None = None


def choose(
    origin: str,
    sent: bool | None,
    *,
    refused: bool,
    listed: Collection[str],
    rolling: bool = False,
) -> Choice:
    """The switch a new source of `origin` stores: the default, off for a `rolling` source
    and else for its origin, on exactly when `listed` holds it, unless `sent` differs,
    which is stored as sent, set by an admin; with none sent, off with no reason for a
    source whose documents are never mined (`refused`). A sent switch equal to the default
    holds by it: a client that confirms the default its dry run named, as the add after a
    Slack notice does, sends it."""
    if refused:
        return Choice(False, "") if sent is None else Choice(sent, SET_BY_ADMIN, sent)
    default = not rolling and origin in listed
    if sent is not None and sent != default:
        return Choice(sent, SET_BY_ADMIN, sent)
    if rolling:
        return Choice(False, ROLLING, sent)
    return Choice(default, ORIGIN_LISTED if default else ORIGIN_NOT_LISTED, sent)


def applied(choice: Choice) -> list[Applied]:
    """An answer's `applied` for the switch a new source took, when its default holds it:
    sent as none (`requested` null) or as the default. A rolling source's names no
    setting, which did not decide it."""
    if choice.reason == ROLLING:
        return [
            Applied(field="mine_decisions", requested=choice.sent, served=False, reason=ROLLING)
        ]
    if choice.reason not in _BY_ORIGIN:
        return []
    return [
        Applied(
            field="mine_decisions",
            requested=choice.sent,
            served=choice.on,
            setting="knowledge_mine_decisions_default_origins",
            reason="default",
        )
    ]


def reason_options(choice: Choice) -> dict[str, str]:
    """The mining options a new native source stores for `choice`, whose switch is its
    row's: the reason the switch holds."""
    return {REASON_KEY: choice.reason}


def switch_options(choice: Choice) -> dict[str, bool | str]:
    """The mining options that hold `choice` on a source whose switch lives there (a worker
    assignment, or a per-item source: a mirrored or observed one): the switch, and the
    reason it holds."""
    return {"mine_decisions": choice.on, REASON_KEY: choice.reason}


def set_switch(options: Mapping[str, Any], on: bool, *, held: bool = False) -> dict[str, Any]:
    """A source's decoded mining options `options` with the switch an admin sent, on a
    source whose switch lives there: as stored when they hold that switch already, so a
    switch its origin's default set keeps that reason, as a native source's does, unless
    a window holds that switch off (`held`, `mining.window_holds`) and the admin turns it
    on; else with the switch and the reason that it is the admin's."""
    if options.get("mine_decisions") == on and not (on and held):
        return dict(options)
    return {**options, **switch_options(Choice(on, SET_BY_ADMIN))}


def stored_reason(options: Mapping[str, Any]) -> str:
    """The reason a source's decoded mining options (`source_controls.mining_options`)
    record; '' for none, or one this build does not know."""
    reason = options.get(REASON_KEY)
    return reason if reason in DEFAULT_REASONS else ""


def shown_reason(reason: str, on: bool, *, rolling: bool) -> str:
    """Why a source's switch holds, from its stored `reason`: a default whose value the
    switch no longer has was changed by an admin since, on a native source, whose switch
    lives apart from the reason. The rolling default of a source no longer `rolling` (its
    terms attested since) that is off holds no reason."""
    if (reason == ORIGIN_LISTED and not on) or (reason in (ORIGIN_NOT_LISTED, ROLLING) and on):
        return SET_BY_ADMIN
    if reason == ROLLING and not rolling:
        return ""
    return reason
