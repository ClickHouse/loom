"""An access mirror's access sets as its writes keep them: the set id each copy row of a
mirror carries, the set rows a write needs before its copy rows, the move of a
document's copy rows when its list changes and its text does not, and each sync turn's
upkeep (`server/core/vectors/index/access_sets.py`, the read they serve).

The sets are kept only where `kept` says so: outside the Postgres authority, whose
access lists ClickHouse does not hold, and once every live process runs the migration
that creates their table (`access_sets.MIGRATION`), since the namespace erasure of a
build before it has no step for that table. Until then a writer stamps no set and writes
no set row, every copy row takes set 0, and a mirror search reads the whole mirror;
neither the move nor the upkeep runs. So a copy row carries a set other than 0 only once
the set's row was written first.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from server.core import governance_journal, instances, pg
from server.core.ch import query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.naming import is_mirror_name
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import access_sets
from server.embedding import get_embedder
from server.knowledge.domain import access_list
from server.knowledge.store import access_sets as store

if TYPE_CHECKING:
    from server.knowledge.app.document_effects import WriteContext

log = logging.getLogger(__name__)

# A copy row's document: (org, namespace, source_uri).
Address = tuple[str, str, str]

# A mirror's sets are counted at most once in this long by each process, however many
# sources feed the mirror: each of their turns runs the upkeep, and its audit.
COUNT_EVERY_S: Final = 600  # not a setting: the count only steers the read, never decides it
# The mirrors this process counted within `COUNT_EVERY_S`, by (org, mirror). A mirror the
# bound drops is counted again sooner, which only steers the read.
_counted: TtlCache[tuple[str, str], bool] = TtlCache(
    COUNT_EVERY_S, name="knowledge.mirror_set_counts"
)
# The margin an audit's moves keep before the lapse of a lease that is never renewed
# (`upkeep`'s `lapses_at`): each of their statements is bound to end before the margin
# starts (`store.restamp`'s `until`).
MOVE_ROOM_S: Final = 30  # not a setting: covers clock skew and a statement's overrun of its bound


async def kept() -> bool:
    """Whether mirrors' access sets are kept: not under the Postgres authority, and every
    live process runs `access_sets.MIGRATION`."""
    return await _kept() is True


async def _kept() -> bool | None:
    """`kept`, None while the live processes cannot be read."""
    if pg.enabled():
        return False
    return await instances.fleet_state_cached(access_sets.MIGRATION)


def set_of(access_json: str) -> tuple[int, list[str]]:
    """The access set of a document stored with `access_json` and its access keys
    (`access_list.access_keys`, the twin of `loom.documents.access_keys`)."""
    keys = access_list.access_keys(access_list.from_json(access_json))
    return access_sets.access_set_id(keys), keys


def address(row: Mapping[str, Any]) -> Address:
    """The document a chunk row or a document row is of."""
    return str(row["org"]), str(row["namespace"]), str(row["source_uri"])


async def copy_sets(
    rows: Iterable[Mapping[str, Any]], lists: Mapping[Address, str]
) -> dict[Address, tuple[int, list[str]]]:
    """The set id and the keys of each mirror document of `rows`, by address, from the
    access list `lists` gives it (its row's `access_json`); none while the sets are not
    `kept`. A document with no set here takes set 0, which a sync turn's audit stamps
    later (`upkeep`)."""
    listed = sorted({at for r in rows if (at := address(r)) in lists and is_mirror_name(at[1])})
    if not listed or not await kept():
        return {}
    return {at: set_of(lists[at]) for at in listed}


async def ensure(sets: Mapping[Address, tuple[int, list[str]]]) -> None:
    """The set rows a chunk batch's copy rows (`copy_sets`) name, before they are
    written."""
    grouped: dict[tuple[str, str], dict[int, list[str]]] = {}
    for (org, namespace, _uri), (set_id, keys) in sets.items():
        grouped.setdefault((org, namespace), {})[set_id] = keys
    for (org, namespace), wanted in sorted(grouped.items()):
        await store.ensure(org, namespace, wanted)


async def after_lists(ctxs: Sequence[WriteContext]) -> None:
    """The copy rows of each stored mirror document whose access keys changed while its
    text did not moved to its new set, one move for each mirror: the write kept its
    chunks, and their copy rows. A failure leaves them in their old set, which the next
    turn's audit repairs. Moves skipped while the live processes cannot be read are
    logged: their rows may hold sets, which the audit moves once they can."""
    moves: dict[tuple[str, str], _Moves] = {}
    for ctx in ctxs:
        row, prior = ctx.row, ctx.prior
        if row is None or prior is None or not is_mirror_name(ctx.namespace):
            continue
        if row.content_sha256 != prior.content_sha256 or row.access_json == prior.access_json:
            continue
        (new, new_keys), (old, _) = set_of(row.access_json), set_of(prior.access_json)
        if new != old:
            # Rows no writer stamped are in set 0, beside those of the prior list's set.
            moves.setdefault((ctx.org, ctx.namespace), _Moves()).add(
                ctx.source_uri, {0, old}, new, new_keys, version=row.version
            )
    if not moves:
        return
    sets_kept = await _kept()
    if sets_kept is None:
        for _org, namespace in sorted(moves):
            log.warning(
                "mirror access sets: %s kept its old sets: the live processes are unread",
                log_value(namespace),
            )
    if not sets_kept:
        return
    for (org, namespace), held in sorted(moves.items()):
        try:
            with query_tag("knowledge.mirror.restamp"):
                await held.apply(org, namespace)
        except Exception as e:  # noqa: BLE001 — a stored list must not fail on its copy's set; the audit moves it
            log.warning(
                "mirror access sets: %s kept its old sets: %s",
                log_value(namespace),
                error_summary(e),
            )


async def upkeep(org: str, mirror: str, source_id: str, *, lapses_at: float = math.inf) -> None:
    """A sync turn's upkeep of `mirror`'s sets, run at the end of each turn of the
    mirrored source `source_id`, a sync's or an assigned worker's, while it holds the
    source's turn lease: the audit moves the source's copy rows whose set is not their
    document's (a lost re-stamp, a row a writer left in set 0) and writes the set rows
    they lack, then the mirror's sets are counted again, whether or not the audit ran to
    its end, unless this process counted them less than `COUNT_EVERY_S` ago. An audit
    whose read runs past its time raises and repairs nothing that turn. Its moves end
    `MOVE_ROOM_S` before `lapses_at`, the monotonic time a lease that is never renewed
    (an assigned worker's) lapses: each statement is bound to end by then, and the first
    one that cannot raises, leaving the rest to the next turn. The audit keeps to the
    turn's own source, whose turns never overlap and run its writes' moves, so no two
    moves of one document ever run at once. Never raises: the turn's own answer
    stands."""
    if not mirror or not await kept():
        return
    # Housekeeping (no record): a moved row is written under its new set first, and an
    # orphaned set holds no copy row.
    with (
        query_tag("knowledge.mirror.access_sets"),
        governance_journal.not_journalled("knowledge.mirror_access_sets"),
    ):
        try:
            await _repair(org, mirror, source_id, lapses_at)
        except Exception as e:  # noqa: BLE001 — a turn must not fail on its mirror's audit; the next turn runs it again
            log.warning(
                "mirror access sets: %s not audited: %s", log_value(mirror), error_summary(e)
            )
        if not _count_due(org, mirror):
            return
        try:
            await store.refresh(org, mirror, model=get_embedder().model_name)
        except Exception as e:  # noqa: BLE001 — a turn must not fail on its mirror's count; a later turn runs it again
            log.warning(
                "mirror access sets: %s not counted: %s", log_value(mirror), error_summary(e)
            )


def _count_due(org: str, mirror: str) -> bool:
    """Whether this process counts `mirror`'s sets now: not within `COUNT_EVERY_S` of its
    last count, which one that failed is too."""
    if (org, mirror) in _counted:
        return False
    _counted.put((org, mirror), True)
    return True


async def _repair(org: str, mirror: str, source_id: str, lapses_at: float) -> None:
    """The copy rows `store.stamp_drift` finds moved to their documents' sets, in one move
    for the mirror that ends `MOVE_ROOM_S` before `lapses_at`, after the rows of those
    sets are written."""
    drift = await store.stamp_drift(org, mirror, source_id)
    moves = _Moves()
    for r in drift:
        moves.add(
            str(r["source_uri"]),
            {int(r["held"])},
            int(r["want"]),
            list(r["keys"]),
            version=int(r["live_version"]),
        )
    await moves.apply(org, mirror, until=lapses_at - MOVE_ROOM_S)


@dataclass
class _Moves:
    """The moves of one mirror's copy rows, by address, and the keys of each new set."""

    by_uri: dict[str, store.Move] = field(default_factory=dict)
    keys: dict[int, list[str]] = field(default_factory=dict)

    def add(self, uri: str, olds: set[int], new: int, keys: list[str], *, version: int) -> None:
        """The copy rows of `uri` in `olds`, up to the document `version` whose list is
        `keys`, moved to `new`: a set that is also among `olds` keeps its rows, and has
        its row written."""
        self.keys[new] = keys
        held = self.by_uri.get(uri, store.Move(set(), new, version))
        self.by_uri[uri] = store.Move({*held.olds, *olds}, new, max(held.version, version))

    async def apply(self, org: str, mirror: str, *, until: float = math.inf) -> None:
        """The new sets' rows written, then the rows moved by `until`, a monotonic time
        (`store.restamp`), as housekeeping with no record: each moved row is written
        under its new set first."""
        with governance_journal.not_journalled("knowledge.mirror_access_sets"):
            await store.ensure(org, mirror, self.keys)
            await store.restamp(org, mirror, self.by_uri, until=until)
