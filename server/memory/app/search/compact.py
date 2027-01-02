"""Shorten a repeated step block in search hits, only when the caller asks.

The step and the run live on the memory row, not on the search hit. They are
read for the hits in hand and kept off the wire. With the flag off nothing
is read and the text is the stored text.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from server.memory.domain.repeated_blocks import StepRow, compact_repeated_blocks_by_step
from server.memory.store.rows import IdentityKey

log = logging.getLogger(__name__)


def _identity(org: str, namespace: str, hit: Any) -> IdentityKey | None:
    who = getattr(hit, "_row_identity", None)
    key = str(getattr(hit, "memory_key", "") or "")
    if not who or len(who) != 3 or not key:
        return None
    stored = str(getattr(hit, "_row_namespace", "") or "")
    ns = stored or str(getattr(hit, "namespace", "") or "") or namespace
    agent, user, session = (str(part) for part in who)
    return org, ns, agent, user, session, key


def _run_of(hit: Any) -> str:
    run = str(getattr(hit, "_run_id", "") or getattr(hit, "run_id", "") or "")
    if run and run != "-":
        return "run:" + run
    agent = str(getattr(hit, "agent", "") or "")
    user = str(getattr(hit, "user_id", "") or "-")
    session = str(getattr(hit, "session_id", "") or "-")
    return f"who:{agent}/{user}/{session}"


def _seq_of(hit: Any) -> int | None:
    raw = getattr(hit, "_seq", None)
    if raw is None:
        raw = getattr(hit, "seq", None)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


async def attach_step_positions(org: str, namespace: str, hits: list[Any], *, op: str) -> None:
    """Set ``_seq`` and ``_run_id`` from the head the request may read. A missed
    read leaves both unset, and the text stays whole. It is not a degradation:
    the answer is the one the ask would have written with the text whole."""
    by_key: dict[IdentityKey, list[Any]] = defaultdict(list)
    for hit in hits:
        key = _identity(org, namespace, hit)
        if key is not None:
            by_key[key].append(hit)
    if not by_key:
        return
    from server.memory.store.reads import position_heads

    try:
        found = await position_heads(list(by_key))
    except Exception as e:  # noqa: BLE001 — a missed step leaves the repeated text whole
        log.debug("%s step positions unread: %s", op, type(e).__name__)
        return
    for key, (seq, run_id) in found.items():
        if seq is None:
            continue
        for hit in by_key.get(key, ()):
            hit._seq = seq
            hit._run_id = run_id or "-"


def write_compacted_excerpts(hits: list[Any]) -> None:
    """Replace a repeated block in each hit's ``content_excerpt``. The list
    order is the rank order and is not changed."""
    rows = [
        StepRow(_seq_of(hit), _run_of(hit), str(getattr(hit, "content_excerpt", "") or ""))
        for hit in hits
    ]
    texts = compact_repeated_blocks_by_step(rows)
    for hit, text in zip(hits, texts, strict=True):
        if text != (getattr(hit, "content_excerpt", "") or ""):
            hit.content_excerpt = text


async def apply_compact_repeats(inp: Any, hits: list[Any]) -> None:
    """Shorten repeated blocks when ``compact_repeats`` is set. Otherwise return
    without a read. The marker names an earlier step among these hits."""
    if not getattr(inp, "compact_repeats", False):
        return
    await attach_step_positions(str(inp.org), str(inp.namespace), hits, op="memory.search")
    write_compacted_excerpts(hits)
