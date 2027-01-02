"""Which rows a search may read: the `SearchQuery` fields that decide it, and the private
notes a pack's legs leave out."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain.date_range import date_range
from server.memory.api.models_search import MemorySearchFields, MemorySearchInput
from server.memory.app.served_superseded import served_flags


def leg_input(input: MemorySearchInput, ns: str) -> MemorySearchInput:
    """The input a leg of the search `input` reads `ns` with. A pack's search (`_serve_line`)
    reads the private notes of another namespace apart (`search.private`), never in a leg: in
    the pool one could take the place of a row the pack prints, or end the search before the
    public namespaces are read. Those of the addressed namespace are its own memories."""
    if ns == input.namespace or input._serve_line is None or input._private_tag is not None:
        return input
    noteless = input.model_copy()
    noteless._private_tag = ""
    return noteless


def read_filters(input: MemorySearchFields) -> dict[str, Any]:
    """Keyword arguments for `SearchQuery`, from a search input whose read
    scope is already pinned to the caller."""
    dated = date_range(input.since, input.until)
    return {
        "scope": input.scope,
        "agent": input.agent,
        **served_flags(input),
        "reviewed_only": bool(input.reviewed_only),
        "since": dated.since if dated else None,
        "until": dated.until if dated else None,
        "memory_type": input.memory_type or None,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "session_ids": list(input.session_ids or []),
        "run_id": input.run_id,
        "seq": input.seq,
        "seq_from": input.seq_from,
        "seq_to": input.seq_to,
        "near_seq": input.near_seq,
        "seq_window": input.window,
        "tags": list(input.tags or []),
        "tags_soft": bool(input.tags_soft),
        "tags_every": bool(input.tags_every),
        "exclude_tags": list(input.exclude_tags or []),
        "repo_tags": input._repo_tags,
        "private_tag": input._private_tag,
        "category": input.category or "",
        "category_soft": bool(input.category_soft),
        "decision_filter": input._decision_filter,
    }
