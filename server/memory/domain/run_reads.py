"""What a run read, as `loom.run_reads` records it (docs/features/runs.md).

Each row is one entry of one run key (`labels.run_key`, `labels.token_run_key`): a
namespace a reply served an item from, at the namespace's incarnation and under the
audience the read was made for (`READ`); the family that owns the run (`BEGIN`); the run
key of the run it continues (`PARENT`); or a mark that the run lost reads it could not
record (`INCOMPLETE`). A run's reads are those of its chain: the run, then each parent,
up to `PARENT_CHAIN_MAX` runs (`RunReads`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core.label_scope import is_person_entry, person_of

READ: Final = "read"
PARENT: Final = "parent"
BEGIN: Final = "begin"
INCOMPLETE: Final = "incomplete"
# not a setting: run.begin refuses a deeper chain, and a chain read stops here
PARENT_CHAIN_MAX: Final = 16
# not a setting: the rows one level of a chain read returns; one more marks it truncated
READS_MAX: Final = 20_000
# The values `subjects` leaves out: no principal.
_NO_SUBJECT: Final = frozenset({"", "-"})
# The grant cache watermark kind a user or session erasure of runs' reads moves, so each
# process records again a read it remembers recording (`server.memory.app.run_reads`).
ERASED_KIND: Final = "run_reads"


@dataclass(frozen=True, slots=True)
class ServedEntry:
    """A namespace a reply served an item from, at its incarnation."""

    namespace: str
    incarnation: int = 0


@dataclass(frozen=True, slots=True)
class BeginRow:
    """The family that owns a run, from its earliest begin row, and when it began."""

    family: str
    began_at: datetime


@dataclass(frozen=True, slots=True)
class RunReads:
    """What a run's chain recorded. `begin` is None for a token run and an unknown run;
    `entries` the `entry_text` of every read row; `audiences` the audience of each ('' for
    none); `chain` the run keys read, the run first; `recorded` whether any read row was
    found; `incomplete` whether a run of the chain is marked incomplete; `truncated`
    whether a level held more than `READS_MAX` rows, or the parent chain ran past
    `PARENT_CHAIN_MAX` runs."""

    run_key: str
    begin: BeginRow | None
    entries: frozenset[str]
    audiences: frozenset[str]
    chain: tuple[str, ...]
    recorded: bool
    incomplete: bool
    truncated: bool


def entry_text(e: ServedEntry) -> str:
    """A label entry: '<namespace>#<incarnation>', or a person entry whole."""
    return e.namespace if is_person_entry(e.namespace) else f"{e.namespace}#{e.incarnation}"


def subjects_of(
    *, user_id: str, actor: str, family: str, principal_set: str, namespace: str = ""
) -> list[str]:
    """A row's `subjects`: the sorted distinct lower-cased values of the end user, the
    actor, the family, each '|' part of the principal set and, for a row whose namespace
    is a person entry (`user:<P>`, `user:<P>/<bot>`), its person; without '' and '-'. A
    user erasure finds the row through `hasAny(subjects, spellings)` alone."""
    named = [user_id, actor, family, *principal_set.split("|")]
    if is_person_entry(namespace):
        named.append(person_of(namespace))
    return sorted({s.lower() for s in named} - _NO_SUBJECT)
