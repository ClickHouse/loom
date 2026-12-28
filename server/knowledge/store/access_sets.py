"""The statements that keep an access mirror's access sets (`loom.vector_access_sets`)
and the set id of its copy rows (`loom.chunk_ivf.set_id`) in step with its documents'
access lists (`server/core/vectors/index/access_sets.py`).

- `ensure`: a chunk write's sets, before its copy rows, so a stamped row's set has its
  keys, each held as its hash (`access_sets.key_hashes`). A set whose newest row is
  older than `FRESH_S` is written again with its rows, so the orphan delete of
  `refresh`, which spares a set younger than `ORPHAN_GRACE_S`, never deletes a set a
  write is about to use.
- `refresh`, a sync turn's count: one read of every set's rows and copy rows, then only
  the writes it calls for: the delete of the sets no copy row holds, the sets whose rows
  changed counted again, and set 0's row with the mirror's rows.
- `restamp`: a document whose list changed and whose text did not keeps its chunks, so
  its copy rows move to the new set, and so do those an audit finds in a set that is not
  their document's: copied there, then deleted from the old ones, for many documents in
  one pair of statements, each document's rows up to the version whose list it follows,
  each statement bound to end by the move's end when it has one.
- `stamp_drift`: a bounded audit of one source's copy rows whose set is not their
  document's or has no row, which repairs a lost re-stamp, stamps the rows a writer left
  in set 0 and writes a set row that is missing.

Every statement reads and writes one mirror's rows and serves none to a caller. A list
a delete or a move binds rides its URL, so it is cut to what one form field carries.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import checked_attempts, class_timeout_s, decision_settings, statement_class
from server.core.ch_writes import committed_insert_settings
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index.access_sets import TABLE, access_set_id_sql, key_hashes
from server.knowledge.domain.sources import mirror_uri_suffix
from server.knowledge.domain.vector_copy import COPY_COLUMNS

log = logging.getLogger(__name__)

# A set written longer ago than this is written again before a write uses it.
FRESH_S: Final = 1800  # not a setting: half of ORPHAN_GRACE_S, the margin a write takes
# A set no copy row holds is deleted only once its newest row is this old.
ORPHAN_GRACE_S: Final = 3600  # not a setting: far past one chunk write's duration
# The (document, set) pairs the audit repairs in one turn: each moves every copy row the
# document holds in that set.
AUDIT_PAIRS: Final = 1000  # not a setting: what one turn's upkeep may spend
AUDIT_SECONDS: Final = 30  # not a setting: the audit's statement time
COUNT_SECONDS: Final = 30  # not a setting: each statement time of a turn's count
# The orphaned sets one turn's count reads and deletes.
ORPHANS_A_TURN: Final = 10_000  # not a setting: a bound on one read's answer

_MIRROR: Final = "org = {org:String} AND namespace = {ns:String}"
_NOW_NS: Final = "toUInt64(toUnixTimestamp64Nano(now64(9)))"

_HELD: Final = (
    f"SELECT set_id, rows, version < {_NOW_NS} - {{fresh_ns:UInt64}} AS stale "
    f"FROM {TABLE} FINAL WHERE {_MIRROR} AND set_id IN {{ids:Array(UInt64)}}"
)

# What a turn's count calls for, in one row: how many sets other than 0 with a row count
# other rows of the serving model than their copy rows (`changed`); whether set 0 has a
# row (`counted`), with the rows and the mirror's rows it holds (`zero_rows`,
# `zero_total`); set 0's copy rows (`unstamped`) and the mirror's (`copy_rows`); how many
# sets a copy row carries have no row (`unlisted`); and, by the server's clock (`cut`),
# the sets no copy row of any model holds whose newest row is past ORPHAN_GRACE_S
# (`orphans`).
SET_STATE: Final = (
    "SELECT countIf(s.listed AND set_id != 0 AND s.rows != c.n) AS changed, "
    "countIf(s.listed AND set_id = 0) AS counted, "
    "anyIf(s.rows, s.listed AND set_id = 0) AS zero_rows, "
    "anyIf(s.total, s.listed AND set_id = 0) AS zero_total, "
    "anyIf(c.n, set_id = 0) AS unstamped, sum(c.n) AS copy_rows, "
    "countIf(NOT s.listed AND set_id != 0) AS unlisted, "
    f"{_NOW_NS} - {{grace_ns:UInt64}} AS cut, "
    f"groupArrayIf({ORPHANS_A_TURN})(set_id, s.listed AND set_id != 0 AND c.copies = 0 "
    "AND s.version < cut) AS orphans "
    f"FROM (SELECT set_id, rows, total, version, 1 AS listed FROM {TABLE} FINAL "
    f"WHERE {_MIRROR}) AS s FULL OUTER JOIN (SELECT set_id, "
    "countIf(embedding_model = {model:String}) AS n, count() AS copies FROM loom.chunk_ivf "
    f"WHERE {_MIRROR} GROUP BY set_id) AS c USING (set_id) SETTINGS join_use_nulls = 0"
)
# Each set other than 0 with a row whose rows of the serving model changed, written again
# with its key hashes, which are those of every version of it. A retry selects again what
# a cut attempt left, so it is sent without a deduplication token.
COUNT_SETS: Final = (
    f"INSERT INTO {TABLE} (org, namespace, set_id, key_hashes, rows) "
    "SELECT s.org, s.namespace, s.set_id, s.key_hashes, c.n "
    f"FROM (SELECT org, namespace, set_id, key_hashes, rows FROM {TABLE} FINAL "
    f"WHERE {_MIRROR} AND set_id != 0) AS s LEFT JOIN (SELECT set_id, count() AS n "
    f"FROM loom.chunk_ivf WHERE {_MIRROR} AND embedding_model = {{model:String}} "
    "GROUP BY set_id) AS c USING (set_id) WHERE s.rows != c.n SETTINGS join_use_nulls = 0"
)


def _delete_orphans(ids: str) -> str:
    """The delete of the orphaned sets the count read, `ids` a term over their `set_id`
    (`ch_params.one_of`), every version before its cut: a set a write wrote again since
    is kept. It waits for every replica, so the count after it writes none of them."""
    return (
        f"DELETE FROM {TABLE} WHERE {_MIRROR} AND {ids} AND version < {{cut:UInt64}} "
        "SETTINGS lightweight_deletes_sync = 2"
    )


# A move: the copy rows of each (document, old set) pair of `moved` up to the version of
# their document whose list the move follows (`tops`, by its address in `uris`) copied
# into its new set (`to`), but those it holds already (a move cut short between its two
# statements), each row with its own stamps; then the same rows deleted. A row a write
# stores in an old set between the two statements is of a newer version: neither copied
# nor deleted, it stays for the next audit. The copy is an INSERT ... SELECT whose retry
# selects again what a cut attempt left, so it is sent without a deduplication token.
_TO: Final = "transform(source_uri, {uris:Array(String)}, {to:Array(UInt64)}, toUInt64(0))"
_TOP: Final = "transform(source_uri, {uris:Array(String)}, {tops:Array(UInt64)}, toUInt64(0))"
_MOVED: Final = (
    f"(source_uri, set_id) IN {{moved:Array(Tuple(String, UInt64))}} AND doc_version <= {_TOP}"
)
_COPIED: Final = ", ".join(_TO if c == "set_id" else c for c in (*COPY_COLUMNS, *STAMP_COLUMNS))
RESTAMP_COPY: Final = (
    f"INSERT INTO loom.chunk_ivf ({', '.join((*COPY_COLUMNS, *STAMP_COLUMNS))}) "
    f"SELECT {_COPIED} FROM loom.chunk_ivf WHERE {_MIRROR} AND {_MOVED} "
    f"AND (embedding_model, source_uri, chunk_idx, doc_version, {_TO}) NOT IN ("
    "SELECT embedding_model, source_uri, chunk_idx, doc_version, set_id FROM loom.chunk_ivf "
    f"WHERE {_MIRROR} AND source_uri IN {{uris:Array(String)}} AND set_id IN {{to:Array(UInt64)}})"
)
RESTAMP_DELETE: Final = (
    f"DELETE FROM loom.chunk_ivf WHERE {_MIRROR} AND {_MOVED} SETTINGS lightweight_deletes_sync = 2"
)

# The copy rows of one source whose set is not the one their live document's access keys
# name, or is a set with no row, by document and set, with that document's keys and
# version.
_OF_SOURCE: Final = "endsWith(source_uri, {suffix:String})"
STAMP_DRIFT: Final = (
    "SELECT c.source_uri AS source_uri, c.set_id AS held, any(d.want) AS want, "
    "any(d.keys) AS keys, any(d.version) AS live_version "
    "FROM (SELECT DISTINCT source_uri, set_id FROM loom.chunk_ivf "
    f"WHERE {_MIRROR} AND {_OF_SOURCE}) AS c "
    "INNER JOIN (SELECT source_uri, access_keys AS keys, version, "
    f"{access_set_id_sql('access_keys')} AS want FROM loom.documents FINAL "
    f"WHERE {_MIRROR} AND {_OF_SOURCE} AND superseded_at IS NULL) AS d USING (source_uri) "
    "WHERE c.set_id != d.want OR (c.set_id != 0 AND c.set_id NOT IN "
    f"(SELECT set_id FROM {TABLE} WHERE {_MIRROR})) "
    "GROUP BY c.source_uri, c.set_id LIMIT {n:UInt32}"
)


def _mirror(org: str, namespace: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace}


async def ensure(
    org: str,
    namespace: str,
    sets: Mapping[int, Sequence[str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """A row of each of `sets` (set id -> access keys) in the mirror `namespace`, the keys
    held as their hashes, written where there is none, rows 0, and where the newest is
    older than `FRESH_S`, with its rows. Set 0 is no list's and takes none."""
    wanted = {s: key_hashes(keys) for s, keys in sets.items() if s}
    if not wanted:
        return
    client = ch or _default_client()
    held = await client.query_all(
        _HELD,
        params={**_mirror(org, namespace), "ids": sorted(wanted), "fresh_ns": FRESH_S * 10**9},
        settings=decision_settings(),
    )
    fresh = {int(r["set_id"]) for r in held if not r["stale"]}
    counted = {int(r["set_id"]): int(r["rows"]) for r in held}
    rows = [
        {
            "org": org,
            "namespace": namespace,
            "set_id": s,
            "key_hashes": hashes,
            "rows": counted.get(s, 0),
        }
        for s, hashes in sorted(wanted.items())
        if s not in fresh
    ]
    if rows:
        await client.insert(TABLE, rows, settings=committed_insert_settings())


async def refresh(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> None:
    """The mirror's sets counted again from one read (`SET_STATE`), with only the writes
    it calls for: the delete of the sets no copy row holds once past `ORPHAN_GRACE_S`,
    first, so the count writes none of them again; the sets whose rows of `model`
    changed written again; and set 0's row with the mirror's rows, once every set a copy
    row carries has a row and then when either changed, which lets a search read the
    mirror by its ranges (`access_sets.reader_sets`). A failed delete leaves its sets to
    the next turn and the count goes on. Its read and its rewrite of the sets run for at
    most `COUNT_SECONDS` each. A decision statement: a cached condition could take a set
    that holds copy rows for an orphan."""
    client = ch or _default_client()
    mirror = _mirror(org, namespace)
    bounded = {"max_execution_time": COUNT_SECONDS}
    [state] = await client.query_all(
        SET_STATE,
        params={**mirror, "model": model, "grace_ns": ORPHAN_GRACE_S * 10**9},
        settings={**decision_settings(), **bounded},
    )
    if state["orphans"]:
        try:
            for ids, bound in ch_params.one_of_by_statement(
                "set_id", sorted(state["orphans"]), "ids", of="UInt64"
            ):
                params = {**mirror, **bound, "cut": int(state["cut"])}
                await client.execute(_delete_orphans(ids), params=params)
        except Exception as e:  # noqa: BLE001 — a set kept a turn longer must not stop the count
            log.warning(
                "mirror access sets: %s kept its orphaned sets: %s",
                log_value(namespace),
                error_summary(e),
            )
    if state["changed"]:
        await client.execute(
            COUNT_SETS, params={**mirror, "model": model}, settings=bounded, dedup=False
        )
    # Set 0's row, its copy rows and the mirror's: first once every set a copy row carries
    # has a row, then whenever either changed.
    zero = (int(state["unstamped"]), int(state["copy_rows"]))
    held = (int(state["zero_rows"]), int(state["zero_total"])) if state["counted"] else None
    if zero != held and (held is not None or not state["unlisted"]):
        row = {"org": org, "namespace": namespace, "set_id": 0, "key_hashes": []}
        row |= {"rows": zero[0], "total": zero[1]}
        await client.insert(TABLE, [row], settings=committed_insert_settings())


class Move(NamedTuple):
    """A document's move: the sets its copy rows leave, the set they move to, and the
    version of the document whose list the move follows, its rows' newest: a row of a
    newer version, stored after the move read its document, is left where it is."""

    olds: Collection[int]
    new: int
    version: int


# A move's document and the sets its rows leave but its new one.
_Pending = tuple[str, list[int], Move]


def _move_widths(move: _Pending) -> tuple[int, int, int, int]:
    """The bytes a move adds to each list the move binds in its URL: its pairs, its
    address, its new set and its version."""
    uri, olds, m = move
    pairs = sum(ch_params.url_width((uri, old)) for old in olds)
    return (
        pairs,
        ch_params.url_width(uri),
        ch_params.url_width(m.new),
        ch_params.url_width(m.version),
    )


async def restamp(
    org: str,
    namespace: str,
    moves: Mapping[str, Move],
    *,
    until: float = math.inf,
    ch: _CHClient | None = None,
) -> None:
    """The copy rows each document of `moves` (by address) holds in its old sets, up to
    its version, moved to its new set, in as few pairs of statements as carry the moves:
    each list they bind fits one form field of their URL (`ch_params.FIELD_BYTES`), as
    it is percent-encoded. A move that must end by `until`, a monotonic time, sends each
    statement bound to end by then (`_ending_by`), and raises TimeoutError at the first
    attempt it cannot send: the rows stay where the statements before it left them, a row
    copied and not yet deleted in both sets, as after any move cut short."""
    pending: list[_Pending] = [
        (uri, olds, m)
        for uri, m in sorted(moves.items())
        if (olds := sorted(set(m.olds) - {m.new}))
    ]
    client = ch or _default_client()
    for part in ch_params.chunks_multi(pending, widths=_move_widths):
        moved = {
            **_mirror(org, namespace),
            "moved": [(u, o) for u, olds, _ in part for o in olds],
            "uris": [u for u, _, _ in part],
            "tops": [m.version for _, _, m in part],
        }
        with _ending_by(RESTAMP_COPY, until) as bound:
            await client.execute(
                RESTAMP_COPY,
                params={**moved, "to": [m.new for _, _, m in part]},
                settings=bound,
                dedup=False,
            )
        with _ending_by(RESTAMP_DELETE, until) as bound:
            await client.execute(RESTAMP_DELETE, params=moved, settings=bound)


@contextmanager
def _ending_by(sql: str, until: float) -> Iterator[dict[str, Any] | None]:
    """The settings of the move statement `sql` the block sends to end by `until`, a
    monotonic time: its class's bound (`class_timeout_s`) cut to the time left, as
    `max_execution_time`; None for no end. The client retries inside one call, so each
    attempt is checked before it is sent (`checked_attempts`), the first after its wait
    for a pool slot: TimeoutError, that attempt not sent, with under a second left, so
    the bound never rounds to 0, which ClickHouse reads as none, and for a retry with
    less than its bound left. The first attempt ends at most its wait past `until`, a
    retry by then."""
    if until == math.inf:
        yield None
        return
    usual = class_timeout_s(statement_class(sql))
    left = until - time.monotonic()
    bound = round(min(usual, left) if usual > 0 else left, 3)
    retry = False

    def check() -> None:
        nonlocal retry
        left = until - time.monotonic()
        if left < 1 or (retry and left < bound):
            raise TimeoutError("a move statement would end past the move's end")
        retry = True

    with checked_attempts(check):
        yield {"max_execution_time": bound}


async def stamp_drift(
    org: str, namespace: str, source_id: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `AUDIT_PAIRS` (document, set) pairs of the source `source_id` in the mirror
    whose copy rows' set (`held`) is not their live document's (`want`, with its `keys`
    and `live_version`) or has no row. A read that runs past `AUDIT_SECONDS` raises: it
    repairs nothing that turn."""
    return await (ch or _default_client()).query_all(
        STAMP_DRIFT,
        params={
            **_mirror(org, namespace),
            "suffix": mirror_uri_suffix(source_id),
            "n": AUDIT_PAIRS,
        },
        settings={"max_execution_time": AUDIT_SECONDS},
    )
