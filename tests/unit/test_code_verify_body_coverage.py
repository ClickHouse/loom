"""A bounded read of some overloads cannot disprove a call by the whole set."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_verify import CodeVerifyInput
from server.code.app.symbol import verify
from server.code.store.index import CodeRepo


@pytest.mark.parametrize(
    ("case", "reason", "read_count"),
    [
        ("quiet", "no_edge_no_mention", 2),
        ("mention", "no_edge_name_mentioned", 2),
        ("unread", "no_edge_body_incomplete", 2),
        ("single_line", "no_edge_body_incomplete", 2),
        ("mixed_tiers", "no_edge_subject_not_compiler_indexed", 2),
        ("fourth_mentions", "no_edge_body_incomplete", 3),
        ("unqualified", "no_edge_subject_unqualified", 0),
    ],
)
async def test_missing_edge_needs_every_candidate_body(
    monkeypatch: pytest.MonkeyPatch, case: str, reason: str, read_count: int
) -> None:
    repo = AsyncMock(spec=CodeRepo)
    callers: list[dict[str, Any]] = [
        dict(
            qualified_name="Jobs::run",
            name="run",
            tier="scip",
            kind="function",
            symbol_id=str(i),
            path=f"lib/{i}.cpp",
            start_line=10,
            end_line=12,
        )
        for i in range(4 if case == "fourth_mentions" else 2)
    ]
    if case == "mixed_tiers":
        callers[1]["tier"] = "treesitter"
    if case == "single_line":
        callers[1]["end_line"] = 10
    callee = dict(
        name="send", qualified_name="Queue::send", symbol_id="to", kind="function", tier="scip"
    )
    repo.symbols_by_name.side_effect = [callers, [callee]]
    repo.edges_for_symbols.return_value = []

    async def body(repo: CodeRepo, org: str, ns: str, row: dict[str, Any]) -> str:
        if row["symbol_id"] == "1" and case == "unread":
            return ""
        if row["symbol_id"] == "3" or (case == "mention" and row["symbol_id"] == "1"):
            return "void run() {\n    send();\n}"
        return "void run() {\n    return;\n}"

    read = AsyncMock(side_effect=body)
    monkeypatch.setattr(verify, "symbol_body", read)
    monkeypatch.setattr(verify, "dispatch_boundaries", AsyncMock(return_value={}))
    subject = "run" if case == "unqualified" else "Jobs::run"
    out = await verify._verify(
        CodeVerifyInput(kind="calls", subject=subject, object="Queue::send"), repo, "o", "n"
    )
    assert out.reason == reason
    assert out.verdict == ("refuted" if case == "quiet" else "not_established")
    assert read.await_count == read_count


async def test_compiler_id_lent_to_siblings_is_not_proof_for_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = AsyncMock(spec=CodeRepo)

    def definition(key: str, start: int, end: int, tier: str = "treesitter") -> dict[str, Any]:
        return dict(
            qualified_name="Jobs::run",
            name="run",
            tier=tier,
            kind="function",
            symbol_id=key,
            path="src/jobs.cpp",
            start_line=start,
            end_line=end,
            extent_commit="b" if tier == "treesitter" else "a",
        )

    repo.functions_for_paths.return_value = [
        definition("first", 1, 3),
        definition("sibling", 5, 7),
        definition("old", 24, 24, "scip"),
    ]
    repo.symbols_by_name.return_value = [
        dict(qualified_name="Queue::send", name="send", tier="scip", kind="method", symbol_id="to")
    ]
    repo.edges_for_symbols.return_value = []
    repo.source_chunks_for_span.return_value = [
        dict(
            content="void Jobs::run() {\n  return;\n}\n", start_line=1, end_line=3, kind="function"
        )
    ]
    monkeypatch.setattr(verify, "dispatch_boundaries", AsyncMock(return_value={}))
    claim = CodeVerifyInput(kind="calls", subject="src/jobs.cpp:2", object="Queue::send")
    (row,) = await verify._resolve_claim_symbol(repo, "o", "n", claim.subject)
    assert row["symbol_id"] == "first" and row["overload_ids"] == ["old"]
    out = await verify._verify(claim, repo, "o", "n")
    assert out.verdict == "not_established" and out.reason == "no_edge_subject_not_compiler_indexed"
