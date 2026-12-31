"""Shared dummies for the corpus cases: identities, vectors, row factories, and the label
scope a case reads under."""

from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.domain.date_range import DateRange
from server.memory.domain.decision_filters import DecisionFilter, filter_of
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import OWNER_TAG

ORG = "o"
NS = "n"
AGENT = "bot"
MODEL = "text-embedding-3-small"
DIM = 1536
VEC = [0.1] * DIM
SMALL_VEC = [0.1] * 8

# How the request's label scope leaves rows out while a case drives (`cases.labels`): ""
# leaves none out, the plain namespace filter every other case renders; "unheld" holds a
# lapsed removal of each target the request does not hold; "unread" is a scope whose
# removal summary could not be read; "own" reads a shadow set that carries items, of
# which a read under `own` serves the rows `OWN_ACTOR` wrote; "kept" reads one of a
# shadow's two kept sets, so a read at a past time leaves out the other's rows.
NARROWING: ContextVar[str] = ContextVar("analyzer_label_narrowing", default="")
# The removal entry an "unheld" scope leaves out.
LAPSED = "r#0:default_label"
# The writer of an "own" scope's rows, and its shadow's sets: one of entries alone, and one
# that carries items.
OWN_ACTOR = "sa:bot"
OWN_SETS = (11, 12)
# A "kept" scope's shadow sets: a person's kept set it reads, and another person's.
KEPT_SETS = (13, 14)


def label_for(targets: Iterable[str] | None) -> LabelScope:
    """The label scope of `targets` (None: every namespace of the org) under `NARROWING`."""
    key = None if targets is None else tuple(sorted(set(targets)))
    form = NARROWING.get()
    if form == "unread":
        return LabelScope(targets=key, summary_unread=True)
    if form == "unheld":
        return LabelScope(targets=key, unheld={t: (LAPSED,) for t in key or (NS,)})
    if form == "own":
        shadows = [shadow_of(t) for t in key or (NS,)]
        return LabelScope(
            targets=key,
            org=ORG,
            shadows=dict.fromkeys(shadows, OWN_SETS),
            per_item=dict.fromkeys(shadows, frozenset(OWN_SETS[1:])),
            own_actor=OWN_ACTOR,
        )
    if form == "kept":
        shadows = [shadow_of(t) for t in key or (NS,)]
        return LabelScope(
            targets=key,
            org=ORG,
            shadows=dict.fromkeys(shadows, KEPT_SETS[:1]),
            kept=dict.fromkeys(shadows, frozenset(KEPT_SETS)),
        )
    return LabelScope(targets=key)


def decision_filter(kind: str, window: DateRange | None = None) -> DecisionFilter | None:
    """A decision read's filter as a case binds it, None when it binds none: `kind` ''
    (no origin), a mined origin, `recorded`, or "person" (a person's tag group of two keys,
    with a mined origin); `window` the said-time window."""
    person = kind == "person"
    groups = (key_tags(["ka", "kb"], (OWNER_TAG,)),) if person else ()
    return filter_of(groups, "chat" if person else kind, window)


def rows_by_substring(table: dict[str, list[dict[str, Any]]]):
    """A `rows(sql, params)` function answering the first matching key."""

    def _rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        for needle, rows in table.items():
            if needle in sql:
                return rows
        return []

    return _rows


def fact_hit(key: str = "deploy_window", **extra: Any) -> dict[str, Any]:
    row = {
        "memory_key": key,
        "memory_type": "preference",
        "content_excerpt": "Deploy Tue/Thu, never Friday",
        "distance": 0.21,
        "rank_score": 0.79,
        "similarity": 0.79,
        "org": ORG,
        "namespace": NS,
        "scope": "private",
        "embedding_model": MODEL,
        "agent": AGENT,
        "user_id": "-",
        "session_id": "s1",
        "value_distance": 0.1,
        "tags": [],
        "entities": [],
        "confidence": 0.9,
        "version": 1,
        "created_at": None,
    }
    row.update(extra)
    return row


def chunk_cand(session: str = "s1", index: int = 3, distance: float = 0.1) -> dict[str, Any]:
    return {
        "session_id": session,
        "chunk_index": index,
        "distance": distance,
        "parent_memory_key": f"p_{session}",
    }
