"""The ClickHouse page read of a first-boot copy into Postgres
(`server/core/mode_steps.py`): the newest row of each key of a table sorted by (org,
namespace, key), a page of keys at a time.

A page is two reads: the keys of the next rows past the cursor, without FINAL so that the
LIMIT stops the read, then the newest row of each key in that range, with FINAL. ClickHouse's
key analysis skips a tuple comparison, so each bound is spelled out column by column. Under
the Postgres authority no build writes a copied table but an erasure, so the copy reads it
frozen (`mode_steps.run_once` reads each page sequentially consistent)."""

from __future__ import annotations

from typing import Any, NamedTuple

from server.core.repo_base import _CHClient

Key = tuple[str, str, str]


class CopyPage(NamedTuple):
    rows: list[dict[str, Any]]
    last: Key | None  # the page's last key; None once the table ended


async def page(
    ch: _CHClient, table: str, key: str, select: str, after: Key, limit: int, *, prefix: str = ""
) -> CopyPage:
    """The newest rows of the next `limit` keys (org, namespace, `key`) of `table` past
    `after`, their `select` columns in key order; with `prefix`, of the keys that start
    with it alone."""
    past = (
        "(org > {a_org:String} OR (org = {a_org:String} AND (namespace > {a_ns:String}"
        f" OR (namespace = {{a_ns:String}} AND {key} > {{a_key:String}}))))"
    )
    start = {"a_org": after[0], "a_ns": after[1], "a_key": after[2]}
    if prefix:
        past += f" AND startsWith({key}, {{prefix:String}})"
        start["prefix"] = prefix
    keys = await ch.query_one(
        f"SELECT count() AS n, max((org, namespace, toString({key}))) AS last FROM ("
        f"SELECT org, namespace, {key} FROM {table} WHERE {past} "
        f"ORDER BY org, namespace, {key} LIMIT {{lim:UInt32}}) SETTINGS max_threads = 1",
        params={**start, "lim": int(limit)},
    )
    if not keys or not int(keys["n"]):
        return CopyPage([], None)
    org, namespace, last_key = (str(v) for v in keys["last"])
    rows = await ch.query_all(
        f"SELECT {select} FROM {table} FINAL "
        f"WHERE org >= {{a_org:String}} AND org <= {{z_org:String}} AND {past} "
        "AND (org < {z_org:String} OR (org = {z_org:String} AND (namespace < {z_ns:String}"
        f" OR (namespace = {{z_ns:String}} AND {key} <= {{z_key:String}})))) "
        f"ORDER BY org, namespace, {key}",
        params={**start, "z_org": org, "z_ns": namespace, "z_key": last_key},
    )
    last = (org, namespace, last_key)
    return CopyPage(rows, last if int(keys["n"]) == limit else None)


__all__ = ["CopyPage", "Key", "page"]
