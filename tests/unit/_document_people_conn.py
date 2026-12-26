"""A dedicated Postgres connection over an org's document heads and owed rows, as a user
erasure's rewrite of the user's name on them (`steps_pg.scrub_pg_document_people`) reads
and rewrites them a page at a time."""

from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from server.core.ascii_case import ascii_lower
from server.erasure.domain.scopes import PERSON_COLUMNS
from server.erasure.store.predicates import PRINCIPAL_KINDS

HEADS, OWED = "loom.knowledge_heads", "loom.knowledge_deliveries"
# Each table's key after the org, which a page's key bound compares.
_KEYS = {HEADS: ("namespace", "source_uri"), OWED: ("namespace", "source_uri", "version")}


class DocumentPeopleConn:
    """A connection over the rows of `rows` (by table, each in key order) that records each
    statement, the ends of its transactions among them, and answers as Postgres would with
    no legal-hold filter. The read of the org's fences answers `fenced`, the read of the
    values longer in bytes than in characters (`pg_spellings.wide_values`) those of the
    rows' person columns, and a page matches a name folded under "C". A page takes, past
    its key bound and up to its size, the rows that name the user in one of
    `PERSON_COLUMNS`: a head whatever the name's time, an owed row only for a name set
    before the page's time bound when it binds one. It stands ERASED in for each name set
    before that bound, a name with no set time none, as the statements read the NULL
    Postgres answers for it, and answers each row's key, how many values it rewrote (`n`)
    and the row's `left_s` as its lease."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]], fenced: float | None = None) -> None:
        self.rows = rows
        self.fenced = fenced
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.statements.append(("BEGIN", ()))
        yield
        self.statements.append(("COMMIT", ()))

    async def fetchval(self, sql: str, *args: Any) -> float | None:
        self._record(sql, args)
        return self.fenced

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        flat = self._record(sql, args)
        if "octet_length(v) > length(v)" in flat:
            values = {str(r[c]) for t in (HEADS, OWED) for r in self.rows[t] for c in r}
            return [{"v": v} for v in sorted(values) if len(v.encode()) > len(v)]
        table = HEADS if f"FROM {HEADS} " in flat else OWED
        # The org, the spellings, ERASED and the time bound if any, then the page size as
        # `$n` and the last row's key after it.
        n = int(flat.split("LIMIT $")[1].split()[0])
        _, spellings, erased, *bound = args[: n - 1]
        limit, after, key = args[n - 1], tuple(args[n:]), _KEYS[table]
        page: list[dict[str, Any]] = []
        for row in self.rows[table]:
            if len(page) == limit:
                break
            named = [c for c in PERSON_COLUMNS if _names(row, c, spellings)]
            rewritten = [c for c in named if not bound or _set_before(row, c, bound[0])]
            taken = named if table == HEADS else rewritten
            if tuple(row[k] for k in key) <= after or not taken:
                continue
            row.update(dict.fromkeys(rewritten, erased))
            page.append(
                {**{k: row[k] for k in key}, "n": len(rewritten), "left_s": row.get("left_s")}
            )
        return page

    def _record(self, sql: str, args: tuple[Any, ...]) -> str:
        flat = " ".join(sql.split())
        self.statements.append((flat, args))
        return flat


def _names(row: dict[str, Any], column: str, spellings: list[str]) -> bool:
    return ascii_lower(re.sub(PRINCIPAL_KINDS, "", str(row.get(column) or ""))) in spellings


def _set_before(row: dict[str, Any], column: str, bound: datetime) -> bool:
    # The row keeps its times as ISO text; a name with no time was set at no known time.
    at = row.get(PERSON_COLUMNS[column])
    return at is not None and datetime.fromisoformat(str(at)) < bound
