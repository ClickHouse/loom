"""The fold of `loom.memory_spelling_freq`, the spelling roll-up `memory.search`'s
lookup reads, as SQL. Pure.

The roll-up counts, per (org, namespace, lowercase word, spelling), the identities of
the served rows that write that spelling. Its refresh view (migration 199) folds new
rows once a minute; the late-row fold and the rebuilds run the same SELECT under
`FINAL` through `fold_sql`, a rebuild one slice of a namespace's keys at a time.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.query_spelling import ROLLUP_WORD_PATTERN
from server.memory.domain.temporal_sql import served_status_sql

TABLE = "loom.memory_spelling_freq"
VIEW = "loom.memory_spelling_freq_refresh"
# The refresh's high-water mark, kept in its sentinel row: it has folded every
# `memory_embeddings` version at or below it.
FOLDED_UP_TO_SQL = (
    "SELECT max(ts_hwm) AS v FROM loom.memory_spelling_freq"
    " WHERE org = '' AND namespace = '' AND word = '' AND spelling = ''"
)


# The rows the roll-up counts: vector rows of the default read set (served statuses, no
# type an unfiltered search leaves out), not deleted. The refresh view's WHERE carries
# the same lists, which a unit test holds to these.
_ROWS = (
    "embedding_dim > 0 AND tombstoned_at IS NULL"
    f" AND {served_status_sql()} AND memory_type NOT IN"
    f" ({', '.join(repr(t) for t in excluded_from_unfiltered_search())})"
)


# Each statement of a rebuild's fold runs under this deadline, which ClickHouse enforces.
# It stops only a read-only statement whose client is gone (`ch.stops_when_cut`), so a
# statement cut off on its client runs on to the deadline.
FOLD_TIMEOUT_S = 60  # not a setting: the claim's TTL and wait are chosen against it
# The rows of a namespace one statement of a rebuild folds at most: 200k rows of 1 KB
# excerpts fold in about 9 s. Each statement also reads every row of the namespace
# under FINAL: the rest of the deadline is left for that read.
SLICE_ROWS = 200_000  # not a setting: chosen against FOLD_TIMEOUT_S
# A rebuild renews its claim while it holds it. One that ends with an exception, cut off
# or with its lease lost, leaves the key to expire (`Lease.let_expire`), since its last
# statement may still land. A lease counts as lost half a TTL after its last renewal and
# the key expires a whole TTL after it, so half a TTL outlasts a statement's deadline and
# its transit.
CLAIM_TTL_S = 3 * FOLD_TIMEOUT_S  # not a setting: follows the fold's deadline
# How long a rebuild, or a namespace erasure, waits for another rebuild's claim: past a
# TTL and a statement, so it outlives a key left to expire. A live holder's fold of a
# large namespace, or its delete, which waits on its mutation, can take longer: a step
# that gives up answers busy and the saga runs it again.
CLAIM_WAIT_S = 300  # not a setting: chosen against the TTL and the fold's deadline


def rebuild_claim(org: str, namespace: str) -> str:
    """The lease every rebuild of the namespace's counts holds from its delete to the
    end of its fold. A fold reads its rows when it starts and lands when it ends, and a
    delete removes only the parts that exist when it starts: a fold that overlapped
    another rebuild's delete would put back the spellings of rows erased meanwhile."""
    return f"spelling.rebuild/{org}/{namespace}"


def fold_sql(where: str) -> str:
    """An INSERT of the roll-up rows of the `loom.memory_embeddings` rows under
    `where`, each key at its latest version. Folding a row twice changes nothing: a
    state counts each identity once."""
    word_re = ROLLUP_WORD_PATTERN.replace("\\", "\\\\")
    return f"""
    INSERT INTO loom.memory_spelling_freq (org, namespace, word, spelling, rows_state, ts_hwm)
    SELECT org, namespace, lower(spelling) AS word, spelling,
           uniqCombinedState(14)((toString(agent), user_id, session_id, toString(scope),
                                  memory_key)),
           max(version)
    FROM loom.memory_embeddings FINAL
    ARRAY JOIN arrayDistinct(extractAll(content_excerpt, '{word_re}')) AS spelling
    WHERE {where} AND {_ROWS}
    GROUP BY org, namespace, word, spelling
    """


# The rows of each namespace `_ROWS` admits, every version: at least the rows the fold of
# the namespace reads.
ROWS_SQL = (
    "SELECT namespace, count() AS n FROM loom.memory_embeddings"
    f" WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND {_ROWS}"
    " GROUP BY namespace"
)
# One slice of a namespace's fold: the keys whose hash falls in it. Every version of a
# key falls in the same slice, and the identity a state counts holds the key, so the
# slices' states merge into the namespace's.
SLICE_FOLD_SQL = fold_sql(
    "org = {org:String} AND namespace = {ns:String}"
    " AND cityHash64(memory_key) % {slices:UInt64} = {slice:UInt64}"
)


def fold_slices(org: str, counts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The parameters of each `SLICE_FOLD_SQL` that together fold the namespaces whose
    `ROWS_SQL` rows are `counts`, each slice over at most `SLICE_ROWS` rows."""
    folds: list[dict[str, Any]] = []
    for row in counts:
        slices = max(1, math.ceil(int(row["n"]) / SLICE_ROWS))
        namespace = str(row["namespace"])
        folds += [
            {"org": org, "ns": namespace, "slices": slices, "slice": i} for i in range(slices)
        ]
    return folds
