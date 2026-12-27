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
