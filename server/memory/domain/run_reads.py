"""What a run read, as `loom.run_reads` records it (docs/features/runs.md).

Each row is one entry of one run key (`labels.run_key`, `labels.token_run_key`): a
namespace a reply served an item from, at the namespace's incarnation and under the
audience the read was made for (`READ`); the family that owns the run (`BEGIN`); the run
key of the run it continues (`PARENT`); or a mark that the run lost reads it could not
record (`INCOMPLETE`). A run's reads are those of its chain: the run, then each parent,
up to `PARENT_CHAIN_MAX` runs (`RunReads`).

A served mirrored document is an item entry (`ITEM`: its mirror in `namespace`, its source
URI in `item`), recorded under each run that holds the read and under the reader's writer
identity key (`WRITER_KEY_PREFIX`), whose rows count only within
`labels_token_run_window_s`; `ITEM_INCOMPLETE` marks a key that lost item reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core.label_scope import is_person_entry, person_of
from server.memory.domain.labels import ItemEntry

READ: Final = "read"
PARENT: Final = "parent"
BEGIN: Final = "begin"
INCOMPLETE: Final = "incomplete"
ITEM: Final = "item"
ITEM_INCOMPLETE: Final = "item_incomplete"
# The prefix of a writer identity key: its rows and markers count only within the window.
WRITER_KEY_PREFIX: Final = "wid:"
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
    """What a run's chain, and the keys read beside it, recorded. `begin` is None for a
    token run and an unknown run; `entries` the `entry_text` of every read row;
    `audiences` the audience of each ('' for none); `chain` the run and the runs it
    continues, the run first; `recorded` whether a run of the chain holds a read row (one
    read beside it does not count); `incomplete` whether a run of the chain is marked
    incomplete (a key read beside it marks only its items); `truncated` whether a level
    held more than `READS_MAX` rows besides its item entries, or the parent chain ran past
    `PARENT_CHAIN_MAX` runs; `items` the item entries; `items_incomplete` whether a key
    lost item reads; `items_truncated` whether a level held more than `READS_MAX` item
    entries; `mirror_reads` the `(run key, mirror)` of each read row of a mirror, and
    `recent_mirror_reads` those last read within `labels_token_run_window_s`."""

    run_key: str
    begin: BeginRow | None
    entries: frozenset[str]
    audiences: frozenset[str]
    chain: tuple[str, ...]
    recorded: bool
    incomplete: bool
    truncated: bool
    items: tuple[ItemEntry, ...] = ()
    items_incomplete: bool = False
    items_truncated: bool = False
    mirror_reads: frozenset[tuple[str, str]] = frozenset()
    recent_mirror_reads: frozenset[tuple[str, str]] = frozenset()


def entry_text(e: ServedEntry) -> str:
    """A label entry: '<namespace>#<incarnation>', or a person entry whole."""
    return e.namespace if is_person_entry(e.namespace) else f"{e.namespace}#{e.incarnation}"


def subjects_of(
    *,
    user_id: str,
    actor: str,
    family: str,
    principal_set: str,
    namespace: str = "",
    reader_person: str = "",
    delegator: str = "",
) -> list[str]:
    """A row's `subjects`: the sorted distinct lower-cased values of the end user, the
    actor, the family, each '|' part of the principal set, the person an item was read as
    and the one it was read for, and, for a row whose namespace is a person entry
    (`user:<P>`, `user:<P>/<bot>`), its person; without '' and '-'. A user erasure finds
    the row through `hasAny(subjects, spellings)` alone."""
    named = [user_id, actor, family, *principal_set.split("|"), reader_person, delegator]
    if is_person_entry(namespace):
        named.append(person_of(namespace))
    return sorted({s.lower() for s in named} - _NO_SUBJECT)
