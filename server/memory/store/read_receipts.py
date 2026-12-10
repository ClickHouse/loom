"""loom.read_receipts: one row per item an agent read's answer carried, with the
revision the read held. Identifiers and a hash only: no content and no query text."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.core.ch_writes import async_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.naming import SENTINEL, named
from server.core.repo_base import _CHClient
from server.memory.domain.read_receipts import Item, Noted

TABLE = "loom.read_receipts"

# The migration that adds the table; an older replica's erasure has no step for it.
MIGRATION = 122  # tests/unit/test_read_receipts.py ties it to the file


@dataclass(frozen=True)
class Reader:
    """Who read, and in which request and run: the same on every row of one answer."""

    org: str
    operation: str
    request_id: str = ""
    run_id: str = ""
    actor: str = ""
    token_id: str = ""
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # The client the request named, '' when it named none: a label, not an identity.
    consumer: str = ""
    # The record time of a read that carried a time field, in epoch nanoseconds; 0 for
    # a read of today's state.
    as_of_ns: int = 0


def build_rows(reader: Reader, served: Sequence[tuple[Item, Noted]]) -> list[dict[str, Any]]:
    """The rows of one answer: each item under the namespace that holds it."""
    now = naive_utc_now_seconds()
    return [
        {
            "ts": now,
            "org": reader.org,
            "namespace": item.namespace,
            "kind": item.kind,
            "item_key": item.key,
            "version": int(noted.version),
            "content_sha256": noted.sha256,
            "doc_version": int(noted.doc_version),
            "chunk_idx": int(item.chunk_idx),
            "operation": reader.operation,
            "request_id": reader.request_id,
            "run_id": reader.run_id or SENTINEL,
            "actor": reader.actor,
            "token_id": reader.token_id,
            "agent": named(reader.agent, wildcard=True) or SENTINEL,
            "user_id": reader.user_id or SENTINEL,
            "session_id": reader.session_id or SENTINEL,
            "consumer": reader.consumer,
            "as_of_ns": int(reader.as_of_ns),
        }
        for item, noted in served
    ]


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    from server.core.repo_base import _default_client

    await (ch or _default_client()).insert(
        TABLE, rows, settings=async_insert_settings(background=True)
    )
