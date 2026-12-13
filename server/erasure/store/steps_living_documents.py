"""Erasure statements of the tables Loom derives from a document's text: its parse
record (`loom.document_parses`) and its anchors (`loom.document_anchors`). Both hold
document text (section paths, declarations) and the identity of the writer.

A namespace's rows go with it. A user's rows go by whole key: every version of a row
shares its key, so deleting only the versions the user wrote would let FINAL serve an
older version again. The documents a user's rows belonged to are returned, for the
caller to have them parsed again. A repair after a completed erasure (`before`) deletes
only the versions written before its census, of every writer, so FINAL serves a key's
version written since and never an older one.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from itertools import batched
from typing import Any

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.store.census import _count_deadline
from server.erasure.store.mutations import delete_scoped, ns_list_predicate, run_lightweight_delete
from server.erasure.store.predicates import NS_EQ

LIVING_TABLES = ("loom.document_parses", "loom.document_anchors")
# each table's ORDER BY after `org`
SORT_KEYS: dict[str, tuple[str, ...]] = {
    "loom.document_parses": ("namespace", "source_uri"),
    "loom.document_anchors": (
        "code_namespace",
        "path",
        "qualified_name",
        "namespace",
        "source_uri",
        "anchor_key",
    ),
}
_KEYS_PER_DELETE = 1_000  # not a setting: bounds one statement's key list
# `uids`: the user's spellings, lower-cased (`folded_spellings`); `user_id` keeps the case
# the token gave it
_USER_IN = "lower(user_id) IN {uids:Array(String)}"
_BEFORE = "version < toUnixTimestamp64Nano({cut:DateTime64(3)})"


async def delete_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete every row of the namespace (or namespaces), or with `before` only the
    versions written before that time: a key written since keeps its newer versions,
    which FINAL still serves. The rows deleted."""
    where = NS_EQ
    params: dict[str, Any] = {"ns": namespace}
    if before is not None:
        where = f"{NS_EQ} AND {_BEFORE}"
        params["cut"] = before
    n = 0
    for table in LIVING_TABLES:
        n += await delete_scoped(
            table, org=org, scope_where=where, params=params, ch=ch, lightweight=True
        )
    return n


def _keys_where(table: str) -> str:
    cols = ", ".join(SORT_KEYS[table])
    types = ", ".join("String" for _ in SORT_KEYS[table])
    return f"org = {{org:String}} AND ({cols}) IN {{keys:Array(Tuple({types}))}}"


async def _delete_rows(ch: _CHClient, table: str, where: str, params: dict[str, Any]) -> int:
    row = await ch.query_one(f"SELECT count() AS n FROM {table} WHERE {where}", params)
    n = int((row or {}).get("n") or 0)
    if n:
        await run_lightweight_delete(table, where=where, params=params, ch=ch)
    return n


async def delete_by_user(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> tuple[int, set[tuple[str, str]]]:
    """Delete every key that holds a row of the user (`spellings`: every spelling of its
    user id, lower-cased), whole; with `before`, only the versions written before that
    time of the keys holding one of the user's. The rows deleted and the
    (namespace, source_uri) of every document whose rows went."""
    ch = ch or _default_client()
    bound = ""
    params: dict[str, Any] = {"org": org}
    if before is not None:
        bound = f" AND {_BEFORE}"
        params["cut"] = before
    n = 0
    touched: set[tuple[str, str]] = set()
    for table in LIVING_TABLES:
        cols = SORT_KEYS[table]
        with sequential_reads():
            found = await query_all_sliced(
                ch,
                f"SELECT DISTINCT {', '.join(cols)} FROM {table}"
                f" WHERE org = {{org:String}} AND {_USER_IN}{bound}",
                params | {"uids": list(spellings)},
                "uids",
            )
        keys = [tuple(str(r[c]) for c in cols) for r in found]
        where = _keys_where(table) + bound
        for part in batched(keys, _KEYS_PER_DELETE):
            n += await _delete_rows(ch, table, where, params | {"keys": list(part)})
        touched |= {(str(r["namespace"]), str(r["source_uri"])) for r in found}
    return n, touched


async def count_before(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    spellings: Sequence[str],
    verified_at: datetime,
    ch: _CHClient | None = None,
) -> int:
    """The rows in a completed erasure's scope written before its census
    (`verified_at`): a namespace's, or a user's under any of `spellings`."""
    if scope_type == "namespace":
        where = ns_list_predicate(NS_EQ) if not isinstance(scope, str) else NS_EQ
        params: dict[str, Any] = {"ns": scope if isinstance(scope, str) else list(scope)}
    else:
        where, params = _USER_IN, {"uids": list(spellings)}
    params |= {"org": org, "cut": verified_at}
    n = 0
    with _count_deadline(scope_type):
        for table in LIVING_TABLES:
            row = await (ch or _default_client()).query_one(
                f"SELECT count() AS n FROM {table}"
                f" WHERE org = {{org:String}} AND {where} AND {_BEFORE}",
                params,
            )
            n += int((row or {}).get("n") or 0)
    return n
