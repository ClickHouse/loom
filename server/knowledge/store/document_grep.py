"""knowledge.grep's statements over loom.documents: the next documents in path order (keys
only); for one key range, each document's size and whether its text satisfies the
condition; and the text of the documents that do.

None runs caller-shaped: the caller reads the ClickHouse code of a read past its byte or
time ceiling (`max_bytes_to_read`, `max_execution_time`, overflow mode `throw`) to shrink
its batch or end its page, and a caller-shaped read would turn that code into a 422.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import label_scope, request_work
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.list_order import PathBound
from server.knowledge.store.documents import excluded_sql, path_after_sql, prefixes_sql


class GrepKey(NamedTuple):
    namespace: str
    source_uri: str


class GrepRow(NamedTuple):
    namespace: str
    source_uri: str
    revision: int
    text_bytes: int  # length(content): the document text's size in bytes
    hit: bool  # whether the text satisfies the condition; the statement returns no text
    hidden_json: str = ""  # the hit row's hidden spans (`hidden_text`); '' for any other row
    hidden_visible: tuple[str, ...] = ()  # the hit row's passages a person shows to agents
    source_class: str = ""  # `imported` or `external` for text copied from outside Loom


def _scope_sql(
    params: dict[str, Any],
    *,
    after: PathBound | None,
    prefixes: Sequence[str],
    exclude: Callable[[dict[str, Any]], str],
) -> str:
    """The terms every grep statement over a key range shares: past `after`, under one of
    `prefixes`, live, and not left out by `exclude`."""
    where = path_after_sql(params, after)
    where += prefixes_sql(params, prefixes)
    where += " AND superseded_at IS NULL"
    return where + excluded_sql(params, exclude)


def _through_sql(params: dict[str, Any], through: GrepKey) -> str:
    """' AND …' keeping the keys up to and including `through` in path order, its values
    set in `params`: a range of the primary key."""
    params["zn"], params["zu"] = through.namespace, through.source_uri
    return (
        " AND (namespace < {zn:String} OR (namespace = {zn:String} AND source_uri <= {zu:String}))"
    )


def _ceilings(bytes_max: int | None, seconds_max: float | None) -> dict[str, Any]:
    """The settings that make a read past `bytes_max` or `seconds_max` fail with its code
    (None: the statement's defaults)."""
    out: dict[str, Any] = {}
    if bytes_max is not None:
        out |= {"max_bytes_to_read": bytes_max, "read_overflow_mode": "throw"}
    if seconds_max is not None:
        out |= {"max_execution_time": seconds_max, "timeout_overflow_mode": "throw"}
    return out


async def grep_keys(
    org: str,
    namespaces: Sequence[str],
    *,
    after: PathBound | None,
    prefixes: Sequence[str],
    exclude: Callable[[dict[str, Any]], str],
    limit: int,
    bytes_max: int | None,
    ch: _CHClient | None = None,
) -> list[GrepKey]:
    """The next `limit` live documents in path order after `after` (Q-G1): key columns only,
    each term a range of the primary key but the withheld one. The read scans the
    namespaces by their names, so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "n": int(limit)}
    label = await label_scope.scope(org, namespaces)
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    where = _scope_sql(params, after=after, prefixes=prefixes, exclude=exclude)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}{where}
        ORDER BY namespace, source_uri
        LIMIT {{n:UInt32}}
        """,
        params=params,
        settings=_ceilings(bytes_max, None),
    )
    return [GrepKey(str(r["namespace"]), str(r["source_uri"])) for r in rows]


async def grep_rows(
    org: str,
    namespaces: Sequence[str],
    *,
    after: PathBound | None,
    through: GrepKey,
    prefixes: Sequence[str],
    exclude: Callable[[dict[str, Any]], str],
    condition: str,
    condition_params: Mapping[str, Any],
    bytes_max: int | None,
    seconds_max: float | None,
    ch: _CHClient | None = None,
) -> list[GrepRow]:
    """Every live document after `after` up to and including `through`, in path order
    (Q-G2), with its size, whether its text satisfies `condition` (a term over `content`
    whose parameters are `condition_params`) and a hit row's hidden spans. The closed key
    range makes the primary key select the batch's granules alone. `bytes_max` sets
    max_bytes_to_read and `seconds_max` max_execution_time, each with overflow mode
    `throw`."""
    params: dict[str, Any] = {"org": org, **condition_params}
    names = await label_scope.where(params, org=org, targets=namespaces)
    where = _through_sql(params, through)
    where += _scope_sql(params, after=after, prefixes=prefixes, exclude=exclude)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, revision, length(content) AS text_bytes,
               {condition} AS hit, if(hit, hidden_json, '') AS hidden_json,
               if(hit, hidden_visible, []) AS hidden_visible,
               toString(source_class) AS source_class
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}{where}
        ORDER BY namespace, source_uri
        """,
        params=params,
        settings=_ceilings(bytes_max, seconds_max),
    )
    return [
        GrepRow(
            str(r["namespace"]),
            str(r["source_uri"]),
            int(r["revision"]),
            int(r["text_bytes"]),
            bool(r["hit"]),
            str(r["hidden_json"]),
            tuple(r["hidden_visible"]),
            str(r["source_class"]),
        )
        for r in rows
    ]


async def grep_texts(
    org: str,
    keys: Sequence[GrepKey],
    *,
    bytes_max: int | None,
    ch: _CHClient | None = None,
) -> dict[GrepKey, tuple[int, str]]:
    """(revision, content) of the live row of each key (Q-G3), in one keyed read; a key
    deleted since Q-G2 is absent. The caller passes a sub-batch: at least one key, their
    text within its fetch cap and the keys within one bound parameter (`ch_params`). No
    LIMIT: the keys bound the answer, and a LIMIT would make ClickHouse read `content` in a
    second pass over the same granules."""
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted({(k.namespace, k.source_uri) for k in keys}),
    }
    names = await label_scope.where_stored(params, org=org, stored=[k.namespace for k in keys])
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, revision, content
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND {names}
          AND superseded_at IS NULL
        """,
        params=params,
        settings=_ceilings(bytes_max, None),
    )
    return {
        GrepKey(str(r["namespace"]), str(r["source_uri"])): (int(r["revision"]), str(r["content"]))
        for r in rows
    }
