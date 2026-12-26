"""Synthetic documents the search tests share.

The whole-identifier set: one needle, the texts that hold it as a whole identifier (in
any case, between parentheses, before a closing full stop, before a ':' and a space,
before a letter outside ASCII), and the decoys that hold it inside a longer identifier
(a digit after it, a letter before it, a '.' and a digit after it).

The reply set (`document_hits`): ten documents of two passages each, as a fresh search
serves them, for the tests that measure what a reply's shape costs."""

from __future__ import annotations

WHOLE_ID_NEEDLE = "x-ab-12"
WHOLE_ID_MATCH = (
    "ref x-ab-12 here",
    "REF X-AB-12 HERE",
    "see (x-ab-12) now",
    "ends x-ab-12.",
    "ref x-ab-12: next",
    "ref x-ab-12é here",
)
WHOLE_ID_DECOY = ("ref x-ab-123 here", "ref xx-ab-12 here", "ref x-ab-12.5 here")


def document_hits(docs: int = 10, passages: int = 2) -> list:
    """`docs` documents of `passages` passages each as the search hits a fresh search
    serves: in rank order, each placed in its document with the read that opens it."""
    from server.core.evidence import SyncedFrom, hit_ref
    from server.knowledge.api.models_knowledge import _SearchHit
    from server.knowledge.app.hit_evidence import default_next
    from server.knowledge.domain.hit_range import text_range

    words = "the rollback runbook names the window, the owner and the checks to run "
    hits = []
    for d in range(docs):
        uri = f"handbook/runbook-{d:02d}.md"
        for p in range(passages):
            content = (f"Step {p + 1} of runbook {d}: " + words * 9)[:640]
            start = 1_200 + p * 700
            hit = _SearchHit(
                source_uri=uri,
                chunk_idx=p + 1,
                content=content,
                tags=["ops", "runbook"],
                distance=round(0.2 + d * 0.01 + p * 0.003, 4),
                similarity=round(0.8 - d * 0.01 - p * 0.003, 4),
                namespace="team",
                title=f"Runbook {d}",
                source_link=f"https://wiki.example.com/handbook/runbook-{d:02d}",
                source_modified_at="2026-11-02T09:30:00Z",
                created_at="2026-10-01T08:00:00Z",
                section_path=[f"Runbook {d}", "Rollback"],
                section="Rollback",
                lexical_score=round(3.5 - d * 0.1, 3),
                score=round(0.031 - d * 0.001 - p * 0.0002, 5),
                format="markdown",
                block_type="paragraph",
                revision=3,
                matched_by=["words", "meaning"],
                ranked_by="fusion",
                synced_from=SyncedFrom(name="wiki"),
                ref=hit_ref("team", uri, p + 1, 3),
            )
            hit.text_range = text_range(start, content, 20 + p * 9, None)
            hit.next = default_next(hit)
            hits.append(hit)
    return hits
