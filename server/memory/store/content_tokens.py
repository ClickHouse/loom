"""Approval tokens from the same JSON cast that committed ClickHouse reads use."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from server.core import pg
from server.core.hashing import served_content_sha256
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.suite_gate import served
from server.memory.domain.trust import content_hash_mode
from server.memory.store.rows import parse_memory_value
from server.memory.store.sql import _LEGACY_VALUE, _served_value


async def write_hashes(
    values: Sequence[Any], *, ch: _CHClient | None = None, legacy: bool = False
) -> dict[str, str]:
    """Serialized value -> its read token, in one bounded batch. A projection token
    comes from ClickHouse, whose common array types cannot be modeled by Python JSON.
    `legacy` also reads old writers' tokens for a complete-mode dedup lookup."""
    texts = sorted({json.dumps(v) for v in values})
    return await _text_hashes(texts, ch=ch, legacy=legacy)


async def _text_hashes(
    texts: Sequence[str], *, ch: _CHClient | None, legacy: bool = False
) -> dict[str, str]:
    if not texts:
        return {}
    if pg.enabled() or (not legacy and content_hash_mode() == "complete"):
        return {s: served_content_sha256(parse_memory_value(s)) for s in texts}
    objects = {s for s in texts if s.lstrip().startswith("{")}
    hashes = await _row_hashes([(s, s) for s in sorted(objects)], ch=ch, legacy=legacy)
    return {
        s: hashes[(s, s)] if s in objects else served_content_sha256(parse_memory_value(s))
        for s in texts
    }


async def _row_hashes(
    values: Sequence[tuple[str, str]], *, ch: _CHClient | None, legacy: bool = False
) -> dict[tuple[str, str], str]:
    if not values:
        return {}
    # A scalar or top-level array beside an empty JSON column uses the stored text
    # in both read modes, so its token needs no cast round-trip.
    scalars = {
        pair: served_content_sha256(parse_memory_value(pair[0]))
        for pair in values
        if not pair[0].lstrip().startswith("{") and len(pair[1]) <= 2
    }
    cast_values = [pair for pair in values if pair not in scalars]
    if not cast_values:
        return scalars
    expression = (
        _LEGACY_VALUE.replace("memory.value", "raw")
        if legacy or content_hash_mode() == "projection"
        else _served_value("raw")
    )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT raw, raw_json, {expression} AS served
        FROM (
            SELECT pair.1 AS raw, pair.2 AS raw_json,
                   ifNull(toString(accurateCastOrNull(raw_json, 'JSON')), '{{}}') AS value_json
            FROM (SELECT arrayJoin({{values:Array(Tuple(String, String))}}) AS pair)
        )
        LIMIT {{cap:UInt32}}
        """,
        params={"values": cast_values, "cap": len(cast_values)},
    )
    hashes = {
        (r["raw"], r["raw_json"]): served_content_sha256(parse_memory_value(r["served"]))
        for r in rows
    }
    if hashes.keys() != set(cast_values):
        raise RuntimeError("the content-token read did not answer every value")
    return scalars | hashes


async def approval_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None,
    hashes: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Transient rows for admission; approval tokens never enter persisted columns.
    Callers may reuse the tokens computed for their response and batch skip checks."""
    tokens = hashes or {}
    pairs = [
        (str(r["value"]), str(r.get("value_json", "{}"))) if served(r) else ("", "") for r in rows
    ]
    missing = sorted(
        {pair for r, pair in zip(rows, pairs, strict=True) if served(r) and pair[0] not in tokens}
    )
    if pg.enabled():
        computed = {pair: served_content_sha256(parse_memory_value(pair[0])) for pair in missing}
    else:
        computed = await _row_hashes(missing, ch=ch)
    return [
        {**r, "approval_sha256": tokens[pair[0]] if pair[0] in tokens else computed[pair]}
        if served(r)
        else dict(r)
        for r, pair in zip(rows, pairs, strict=True)
    ]
