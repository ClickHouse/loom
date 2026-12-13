"""`loom.document_parses`: what Loom derived from one revision of a document's text.

One row per document: its sections with their keys and hashes, its repository scope, its
frontmatter properties and the warnings its anchors drew. A reader trusts a record only
while it is current for the live document (`is_current`). Rows are written by the holder
of the document's claim, after the publish (`knowledge.app.anchoring.write_plans`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, TypedDict, cast

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.anchor_rows import version_after
from server.knowledge.domain.sections import SectionCol

TABLE = "loom.document_parses"
# not a setting: a record per document; one write or outline reads a handful
_RECORDS_MAX = 1_000


class ParseRow(TypedDict):
    org: str
    namespace: str
    source_uri: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    doc_version: int
    revision: int
    content_sha256: str
    parse_version: int
    rules_digest: str
    inputs_sha256: str
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    auto_anchors: int
    sections: list[SectionCol]
    properties: dict[str, str]
    properties_skipped: list[str]
    fm_links: list[tuple[str, str]]
    fm_auto_anchors: int
    fm_check: int
    anchor_warnings: str
    link_warnings: str
    explicit_anchors: int
    parsed_at: datetime
    tombstoned_at: datetime | None
    version: int


def is_current(rec: ParseRow | None, *, content_sha256: str, version: int) -> bool:
    """Whether `rec` was parsed from the live document's text: not tombstoned, and the
    same `content_sha256` (or, for a record stored without one, the same version). Text
    identity only: a caller that needs a parse-version gate adds it."""
    if rec is None or rec["tombstoned_at"] is not None:
        return False
    if rec["content_sha256"]:
        return rec["content_sha256"] == content_sha256
    return rec["doc_version"] == version


async def records(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, ParseRow]:
    """source_uri -> the record of each of `uris` that has one, tombstones included (the
    write path carries section keys from it)."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT * FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND source_uri IN {{uris:Array(String)}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "ns": namespace, "uris": wanted, "n": min(len(wanted), _RECORDS_MAX)},
    )
    return {str(r["source_uri"]): _record(r) for r in rows}


def _record(row: dict[str, Any]) -> ParseRow:
    """A row read back, its named tuples (which the driver reads as dicts) as tuples."""
    row["sections"] = [SectionCol(**s) for s in row["sections"]]
    row["fm_links"] = [(str(link["kind"]), str(link["address"])) for link in row["fm_links"]]
    return cast(ParseRow, row)


async def warning_counts(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], int]:
    """(namespace, source_uri) -> the number of anchor warnings of its live record."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, length(JSONExtractArrayRaw(anchor_warnings)) AS warnings
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
    )
    return {(str(r["namespace"]), str(r["source_uri"])): int(r["warnings"]) for r in rows}


def tombstone(row: ParseRow, at: datetime, *, actor: str) -> ParseRow:
    """A tombstone version of `row` written by `actor`: the document is gone; its next
    write parses again."""
    version = version_after(row["version"], at)
    return cast(ParseRow, {**row, "actor": actor, "tombstoned_at": at, "version": version})


async def insert(rows: Sequence[ParseRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` in one insert, visible to the next FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})
