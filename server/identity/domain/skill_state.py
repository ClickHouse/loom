"""The state of a skill, folded from the acts recorded under its name.

The rows of a skill record acts, never a state. ``save`` stores a revision,
``publish`` and ``reject`` decide one, ``archive`` stops the skill being
served, and ``delete`` voids a revision or, with an empty hash, every revision
up to its number. `fold` is the one reader of an act: which revision is served,
which is the open draft and which numbers come next are its answers, and no
other code derives them from the rows by a rule of its own.

It fails closed. An ``archive``, an act this build does not know, and rows that
share the deciding ``seq`` and disagree all serve nothing, until a decision with
a higher ``seq`` settles them. Pure, no I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

# The acts a row records. `archive` has no branch below: like an act this build
# does not know, it decides and serves nothing.
SAVE = "save"
PUBLISH = "publish"
REJECT = "reject"
ARCHIVE = "archive"
DELETE = "delete"

# The states of a revision.
DRAFT = "draft"  # no decision names it
PUBLISHED = "published"  # it is the served revision
REJECTED = "rejected"  # its last decision is a reject
SUPERSEDED = "superseded"  # it was published; another revision is served
WITHDRAWN = "withdrawn"  # it was published; nothing is served

# A row of one skill: `seq`, `act`, `revision`, `content_sha256`, and any column
# its caller selected, which the fold hands back untouched.
Row = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Served:
    """The revision a reader is served, as the deciding ``publish`` row names it.

    `row` is that row; of several that agree, the first given."""

    revision: int
    content_sha256: str
    row: Row


@dataclass(frozen=True, slots=True)
class Revision:
    """A revision that is not void and has its ``save`` row, which is `row`."""

    revision: int
    content_sha256: str
    state: str
    row: Row


@dataclass(frozen=True, slots=True)
class SkillState:
    """What the rows of one skill say.

    `latest_revision` is 0 for a skill with no revision, which does not exist
    for a read; `open_draft` is 0 when no draft waits. `next_revision` and
    `next_seq` are the numbers a new row takes."""

    served: Served | None
    latest_revision: int
    open_draft: int
    next_revision: int
    next_seq: int
    revisions: Mapping[int, Revision]


class _Act(NamedTuple):
    seq: int
    act: str
    revision: int
    sha256: str
    row: Row


def fold(rows: Iterable[Row]) -> SkillState:
    """The state of one skill from the rows of its name."""
    # One order whatever order the rows came in, so two reads of the same rows
    # give the same answers: by `seq`, and within a `seq` by act, revision and
    # hash. Rows equal in all four keep the order given, so the `row` carried
    # for such a tie follows the read's order.
    acts = sorted(
        (
            _Act(int(r["seq"]), str(r["act"]), int(r["revision"]), str(r["content_sha256"]), r)
            for r in rows
        ),
        key=lambda a: a[:4],
    )
    void = _void(acts)
    served = _served(acts, void)
    revisions = _revisions(acts, void, served)
    latest = max(revisions, default=0)
    return SkillState(
        served=served,
        latest_revision=latest,
        open_draft=latest if latest and revisions[latest].state == DRAFT else 0,
        # Above every row, the rows of void revisions included: a number a
        # deleted revision held is never given to another.
        next_revision=max((a.revision for a in acts), default=0) + 1,
        next_seq=max((a.seq for a in acts), default=0) + 1,
        revisions=revisions,
    )


def _void(acts: list[_Act]) -> Callable[[int], bool]:
    """Whether a number is void: a ``delete`` row names it, or a ``delete`` row
    with an empty hash carries a number at or above it. A void revision is
    never served, never the latest and never answered, whether or not its other
    rows have left the table. Numbers start at 1, so 0 is void."""
    named = {a.revision for a in acts if a.act == DELETE and a.sha256}
    upto = max((a.revision for a in acts if a.act == DELETE and not a.sha256), default=0)
    return lambda revision: revision <= upto or revision in named


def _served(acts: list[_Act], void: Callable[[int], bool]) -> Served | None:
    """The highest `seq` among the rows that are not a ``save``, a ``reject`` or
    a ``delete`` decides, and it serves only when every row of that `seq` is a
    ``publish`` of one revision and one hash, the hash is not empty and the
    revision is not void. An older ``publish`` row never takes its place."""
    deciding = [a for a in acts if a.act not in (SAVE, REJECT, DELETE)]
    if not deciding:
        return None
    top = [a for a in deciding if a.seq == deciding[-1].seq]
    first = top[0]
    if any((a.act, a.revision, a.sha256) != (PUBLISH, first.revision, first.sha256) for a in top):
        return None
    if not first.sha256 or void(first.revision):
        return None
    return Served(first.revision, first.sha256, first.row)


def _revisions(
    acts: list[_Act], void: Callable[[int], bool], served: Served | None
) -> dict[int, Revision]:
    """Each revision that is not void and has its ``save`` row, with its state.

    A ``publish`` or ``reject`` row names a revision by number and hash, so bytes
    never read as decided under a hash they do not have. The last such row
    gives the state of a revision that is not the served one."""
    # Of two `save` rows that hold one number, the later in the fold's order is
    # the revision, so every read answers the same number, hash and state. Of
    # two that are also equal in `seq` and hash, `row` is the later one given.
    saves = {a.revision: a for a in acts if a.act == SAVE and not void(a.revision)}
    decided = {(a.revision, a.sha256): a.act for a in acts if a.act in (PUBLISH, REJECT)}
    serving = (served.revision, served.content_sha256) if served else None
    revisions: dict[int, Revision] = {}
    for number, save in saves.items():
        last = decided.get((number, save.sha256))
        if (number, save.sha256) == serving:
            state = PUBLISHED
        elif last is None:
            state = DRAFT
        elif last == REJECT:
            state = REJECTED
        else:
            state = SUPERSEDED if served else WITHDRAWN
        revisions[number] = Revision(number, save.sha256, state, save.row)
    return revisions
