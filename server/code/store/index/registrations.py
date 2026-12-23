"""Registration facts (loom.code_registrations): each file's live rows, which the per-file
key-diff compares a parse with and `tombstone_file` retires with a deleted file, the rows
that name a function and those at a key (`server/code/app/registrations.py`), the files whose
facts are still to read, and the paths whose rows outlived their file.

A read by path or by key runs with exact mode off (`EXACT_OFF`): both are sort-key columns."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from server.code.domain.extract.registrations import FILE_ROLE, UNREAD
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.rows import CODE_REGISTRATIONS_COLS
from server.code.store.index.sql import EXACT_OFF, _batched

_COLUMNS = ", ".join(CODE_REGISTRATIONS_COLS)
_FACT_COLUMNS = "key, role, path, line, container, receiver, symbol"
# not a setting: the rows one read by function returns, ten times those an answer lists
ROWS_PER_NAME = 201
# not a setting: rows of one key and role a read returns; a key with fewer is whole, and one
# with a tenth of them is already too common to link
ROWS_PER_KEY = 200
_ROWS_AT_KEYS = 5_000  # not a setting: a bound on one read


class RegistrationsMixin(CodeRepoBase):
    """Registration facts."""

    async def live_registrations_for_path(
        self, org: str, ns: str, path: str
    ) -> list[dict[str, Any]]:
        """One path's live rows (`live_registrations_for_paths` for one path)."""
        return (await self.live_registrations_for_paths(org, ns, [path]))[path]

    async def live_registrations_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """The live rows of each path, its `file` row among them, every column (so a
        key-diff can mirror a vanished row into its tombstone), one statement per 100
        paths; every requested path is present, with an empty list for one with none."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            rows = await self._ch.query_all(
                f"""
                SELECT {_COLUMNS}
                FROM loom.code_registrations FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND path IN {{paths:Array(String)}} AND tombstoned_at IS NULL
                {EXACT_OFF}
                """,
                {"org": org, "ns": ns, "paths": batch},
            )
            for r in rows:
                out.setdefault(str(r["path"]), []).append(r)
        return out

    async def registrations_of(
        self, org: str, ns: str, symbols: list[str], roles: Collection[str], first: list[str]
    ) -> list[dict[str, Any]]:
        """The live rows of `roles` that name one of `symbols`, at most `ROWS_PER_NAME`: by
        path and line, those of the paths `first` before the others. Found by the bloom index
        on `symbol`, which is no sort-key column, so exact mode stays on."""
        return await self._ch.query_all(
            f"""
            SELECT {_FACT_COLUMNS}
            FROM loom.code_registrations FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND symbol IN {{symbols:Array(String)}} AND role IN {{roles:Array(String)}}
              AND tombstoned_at IS NULL
            ORDER BY path IN {{first:Array(String)}} DESC, path, line, key, role, ordinal
            LIMIT {ROWS_PER_NAME}
            """,
            {"org": org, "ns": ns, "symbols": symbols, "roles": sorted(roles), "first": first},
        )

    async def registrations_at(self, org: str, ns: str, keys: list[str]) -> list[dict[str, Any]]:
        """The live rows at `keys`, by key and role, at most `ROWS_PER_KEY` of each: one key
        range per key."""
        return await self._ch.query_all(
            f"""
            SELECT {_FACT_COLUMNS}
            FROM loom.code_registrations FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND key IN {{keys:Array(String)}} AND tombstoned_at IS NULL
            ORDER BY key, role, path, line, ordinal
            LIMIT {ROWS_PER_KEY} BY key, role
            LIMIT {_ROWS_AT_KEYS}
            {EXACT_OFF}
            """,
            {"org": org, "ns": ns, "keys": keys},
        )

    async def files_without_registrations(
        self,
        org: str,
        ns: str,
        langs: Collection[str],
        version: int,
        after: str,
        limit: int,
        retry_s: int,
    ) -> list[dict[str, Any]]:
        """The next `limit` live files past `after`, in order of `path`, whose facts were
        not read at their blob under rules of `version` or a higher one: `path`, `lang`,
        `blob` ('' on a row that recorded none), `size` and the `commit` of the file's
        row. A blob that could not be read (`UNREAD`) is left out until `retry_s` seconds
        after the try. The `file` rows compared are one key range."""
        return await self._ch.query_all(
            f"""
            SELECT path, lang_now AS lang, blob, size, commit
            FROM
            (
                SELECT
                    path,
                    argMax(lang, version) AS lang_now,
                    toStringCutToZero(argMax(blob_sha, version)) AS blob,
                    argMax(size_bytes, version) AS size,
                    toStringCutToZero(argMax(indexed_commit, version)) AS commit,
                    argMax(tombstoned_at IS NULL, version) AS live
                FROM loom.code_files
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND path > {{after:String}}
                GROUP BY path
            )
            WHERE live AND lang_now IN {{langs:Array(String)}} AND (path, blob) NOT IN
            (
                SELECT path, argMax(symbol, version)
                FROM loom.code_registrations
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND key = '' AND role = '{FILE_ROLE}' AND path > {{after:String}}
                GROUP BY path
                HAVING argMax(tombstoned_at IS NULL, version)
                   AND (
                       argMax(facts_version, version) >= {{version:UInt16}}
                       OR argMax(facts_version, version) = {UNREAD}
                          AND max(version)
                              > toUnixTimestamp64Nano(now64(9)) - {{retry_s:UInt32}} * 1000000000
                   )
            )
            ORDER BY path
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "langs": sorted(langs),
                "version": version,
                "after": after,
                "limit": limit,
                "retry_s": retry_s,
            },
        )

    async def orphan_registration_paths(
        self, org: str, ns: str, grace_s: int, limit: int
    ) -> list[str]:
        """The first `limit` paths with live rows and no live `code_files` row whose
        newest row is older than `grace_s` seconds, in path order: a file deleted while a
        build that does not retire them served, or while the facts were off. A file being
        ingested writes these rows before its file row, so its young rows are kept."""
        rows = await self._ch.query_all(
            f"""
            SELECT path
            FROM loom.code_registrations FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND tombstoned_at IS NULL
              AND path NOT IN (
                  SELECT path FROM loom.code_files FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND tombstoned_at IS NULL
              )
            GROUP BY path
            HAVING max(version) < toUnixTimestamp64Nano(now64(9)) - {{grace_s:UInt32}} * 1000000000
            ORDER BY path
            LIMIT {{limit:UInt32}}
            {EXACT_OFF}
            """,
            {"org": org, "ns": ns, "grace_s": grace_s, "limit": limit},
        )
        return [str(r["path"]) for r in rows]
