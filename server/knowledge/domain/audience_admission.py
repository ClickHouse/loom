"""Audience admission: a collection admin's enrolment of bots on a source read per item,
each bot bound to group audiences (docs/architecture/security.md, "Per-item content under
an audience bound to a bot").

A binding names one group (`group:<id>`), the private conversation whose members the bot
answers there, and the person accountable for it. A binding whose bot's host keeps its
answers to the group names no conversation and says so (`host_enforced`). The source keeps
its enrolments under AUDIENCE_ADMISSION in its options, each bot once with its bindings
sorted, written only once every live process keeps the key (AUDIENCE_ADMISSION_MIGRATION):
an older build's rewrite of the row drops it. A stored value that does not read admits
nothing. A user erasure writes ERASED in place of the accountable person it erases
(`accountable_erased`): no login handle spells it, so the binding stays and admits
nothing. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final

from server.core.principals import GROUP

AUDIENCE_ADMISSION: Final = "audience_admission"
# schemas/migrations/517_audience_admission_gate.sql: a source's enrolments are stored only
# once every live process runs it (`machines.fleet_at`).
AUDIENCE_ADMISSION_MIGRATION: Final = 517
MAX_BOTS: Final = 20  # not a setting: the update op's wire contract, a source's bots
MAX_BINDINGS: Final = 50  # not a setting: the same contract, one bot's bindings on a source
# not a setting: a conversation's id as a chat source names it
CONVERSATION_RE: Final = r"^[A-Za-z0-9_-]{0,64}$"
# What a user erasure writes in place of a binding's accountable person, the word it writes
# over each identifier it scrubs (`erasure.domain.scopes.ERASED`, which imports this
# package): no login handle spells it.
ERASED: Final = "<erased>"


@dataclass(frozen=True, slots=True, order=True)
class Binding:
    """One audience a bot answers under: `group` as an audience names it (`group:<id>`),
    the conversation's id in the chat source that holds it ('' for `host_enforced`), and
    the accountable person's login handle."""

    group: str
    conversation: str
    host_enforced: bool
    accountable: str

    def stored(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "conversation": self.conversation,
            "host_enforced": self.host_enforced,
            "accountable": self.accountable,
        }


@dataclass(frozen=True, slots=True)
class Enrolment:
    """A bot, by name, enrolled on the source, and the audiences it is bound to."""

    bot: str
    bindings: tuple[Binding, ...]


def normalized(enrolments: Iterable[Enrolment]) -> tuple[Enrolment, ...]:
    """`enrolments` as the source stores them: by bot name, each bot once with the union of
    its bindings, each binding once and in order; a bot with no binding is not enrolled."""
    merged: dict[str, set[Binding]] = {}
    for e in enrolments:
        merged.setdefault(e.bot, set()).update(e.bindings)
    return tuple(
        Enrolment(bot, tuple(sorted(held))) for bot, held in sorted(merged.items()) if held
    )


def stored(enrolments: Iterable[Enrolment]) -> list[dict[str, Any]]:
    """The value stored under AUDIENCE_ADMISSION: [] for no enrolment."""
    return [
        {"bot": e.bot, "bindings": [b.stored() for b in e.bindings]} for e in normalized(enrolments)
    ]


def _binding(raw: object) -> Binding | None:
    if not isinstance(raw, Mapping):
        return None
    group, conversation = raw.get("group"), raw.get("conversation")
    host_enforced, accountable = raw.get("host_enforced"), raw.get("accountable")
    if not (
        isinstance(group, str)
        and group.startswith(GROUP)
        and isinstance(conversation, str)
        and isinstance(host_enforced, bool)
        and isinstance(accountable, str)
        and accountable
        and bool(conversation) != host_enforced
    ):
        return None
    return Binding(group, conversation, host_enforced, accountable)


def parse(value: object) -> tuple[Enrolment, ...] | None:
    """The enrolments a stored value holds; () for none stored, None for a value that does
    not read, which enrols no bot."""
    if value is None:
        return ()
    if not isinstance(value, list):
        return None
    out: list[Enrolment] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            return None
        bot, bindings = raw.get("bot"), raw.get("bindings")
        if not isinstance(bot, str) or not bot or not isinstance(bindings, list):
            return None
        parsed = [_binding(b) for b in bindings]
        if any(b is None for b in parsed):
            return None
        out.append(Enrolment(bot, tuple(b for b in parsed if b is not None)))
    return normalized(out)


def names_accountable(enrolments: Iterable[Enrolment], spellings: Collection[str]) -> bool:
    """Whether a binding of `enrolments` names one of the lower-cased `spellings` as its
    accountable person."""
    return any(b.accountable.lower() in spellings for e in enrolments for b in e.bindings)


def accountable_erased(
    enrolments: Iterable[Enrolment], spellings: Collection[str]
) -> tuple[Enrolment, ...]:
    """`enrolments` with ERASED in place of each accountable person whom one of the
    lower-cased `spellings` names, normalized: the bindings stay, and admit nothing."""
    return normalized(
        Enrolment(
            e.bot,
            tuple(
                replace(b, accountable=ERASED) if b.accountable.lower() in spellings else b
                for b in e.bindings
            ),
        )
        for e in enrolments
    )


def pairs(enrolments: Iterable[Enrolment]) -> frozenset[tuple[str, Binding]]:
    """Each (bot, binding) the enrolments hold."""
    return frozenset((e.bot, b) for e in enrolments for b in e.bindings)


def widens(held: Iterable[Enrolment], wanted: Iterable[Enrolment]) -> bool:
    """Whether storing `wanted` over `held` adds a binding, which admits per-item content
    to a bot under an audience it was not admitted under: a removal alone narrows."""
    return bool(pairs(wanted) - pairs(held))


__all__ = [
    "AUDIENCE_ADMISSION",
    "AUDIENCE_ADMISSION_MIGRATION",
    "CONVERSATION_RE",
    "ERASED",
    "MAX_BINDINGS",
    "MAX_BOTS",
    "Binding",
    "Enrolment",
    "accountable_erased",
    "names_accountable",
    "normalized",
    "pairs",
    "parse",
    "stored",
    "widens",
]
