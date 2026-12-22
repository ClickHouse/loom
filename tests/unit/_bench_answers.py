"""A knowledge search's answer as the server serves it to the retrieval bench harnesses:
the reranker in force on the knowledge leg of `coverage`, and the one applied in
`reranked_by`."""

from __future__ import annotations

from typing import Any


def under(reranker: str, state: str = "applied", **leg: Any) -> tuple[dict, dict]:
    """The section fields and the coverage of an answer under the reranker `reranker` in
    force ("" for none): the knowledge leg names it in `rerank`, whether it was applied
    (`state` `applied`) or skipped, and the section names it in `reranked_by` when it was
    applied. `leg` adds fields to the knowledge leg, such as its `literal`."""
    knowledge: dict[str, Any] = {"leg": "knowledge", "state": "searched", **leg}
    if reranker:
        knowledge["rerank"] = {"endpoint": reranker, "state": state}
    return {"reranked_by": reranker if state == "applied" else ""}, {"legs": [knowledge]}


def answer_under(
    results: list[dict],
    reranker: str = "",
    state: str = "applied",
    *,
    query: bool = False,
    **leg: Any,
) -> dict:
    """An answer holding `results` under the reranker `reranker` in force (`under`):
    `knowledge.search`'s, or with `query` that of `search.query` asked for its knowledge
    section alone."""
    section, coverage = under(reranker, state, **leg)
    if query:
        return {"knowledge": {"results": results, **section}, "coverage": coverage}
    return {"results": results, **section, "coverage": coverage}
