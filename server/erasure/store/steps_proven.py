"""The shared proven-query records a user wrote (`server.live.domain.proven`): rows of
agent, user and session `-`, which no step that matches a user id finds, found by the
principal their actor names (`PROVEN_QUERY_ACTOR`) in ClickHouse's current rows and
history, a tombstoned version too. The user saga's `memory.proven_query_by_actor` purges
them by key, and its census counts what is left of them per table (`PROVEN_RESIDUE`).

No sort key orders the rows by their actor: each statement reads the org's rows of both
tables, which the `actor_subject_bloom` index narrows to the granules holding the user.
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import Iterator, Sequence
from typing import Final

from server.core.ch import class_timeout_s, decision_reads, sequential_reads, statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.predicates import PROVEN_QUERY_ACTOR

PROVEN_TABLES: Final = ("loom.memory", "loom.memory_versions")
# The census keys of the records left, one per table, and the step that purges them.
PROVEN_PREFIX: Final = "proven_query:"
PROVEN_RESIDUE: Final = tuple(f"{PROVEN_PREFIX}{t}" for t in PROVEN_TABLES)
PROVEN_STEP: Final = "memory.proven_query_by_actor"

_KEYS: Final = " UNION DISTINCT ".join(
    f"SELECT DISTINCT namespace, memory_key FROM {t}"
    f" WHERE org = {{org:String}} AND {PROVEN_QUERY_ACTOR}"
    for t in PROVEN_TABLES
)


async def proven_query_keys(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """The keys of the records the user (`spellings`, lower-cased) wrote, by namespace,
    each sorted (`_read`): sequential consistency finds a record written just before the
    erasure."""
    if not spellings:
        return {}
    client = ch or _default_client()
    with _read():
        rows = await client.query_all(_KEYS, {"org": org, "spellings": list(spellings)})
    found: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        found[str(r["namespace"])].add(str(r["memory_key"]))
    return {ns: sorted(keys) for ns, keys in sorted(found.items())}


async def count_proven_queries(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The rows of the records the user wrote left in each table, by census key
    (`PROVEN_RESIDUE`), read as `proven_query_keys` reads them."""
    out = dict.fromkeys(PROVEN_RESIDUE, 0)
    if not spellings:
        return out
    client = ch or _default_client()
    params = {"org": org, "spellings": list(spellings)}
    with _read():
        for table, key in zip(PROVEN_TABLES, PROVEN_RESIDUE, strict=True):
            row = await client.query_one(
                f"SELECT count() AS n FROM {table}"
                f" WHERE org = {{org:String}} AND {PROVEN_QUERY_ACTOR}",
                params,
            )
            out[key] = int((row or {}).get("n") or 0)
    return out


@contextlib.contextmanager
def _read() -> Iterator[None]:
    """How both reads run: decision statements whose answer decides what an erasure
    removes, with sequential consistency, under the DDL class's deadline."""
    with sequential_reads(), decision_reads(), statement_timeout(class_timeout_s("ddl")):
        yield
