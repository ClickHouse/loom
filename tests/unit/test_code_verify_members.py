"""Verification keeps dotted owners in the evidence and uses the member for mentions."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.api.models_verify import CodeVerifyInput
from server.code.app.symbol import verify
from server.code.store.index import CodeRepo


@pytest.mark.parametrize(
    ("written", "verdict"),
    [
        ("lib.Job::Outer.Job.run", "confirmed"),
        ("Outer.Job.run", "confirmed"),
        ("run", "confirmed"),
        ("Outer.Other.run", "refuted"),
        ("other.Job::Outer.Job.run", "refuted"),
        ("mod::schema.daily", "confirmed"),
        ("mod::other.daily", "refuted"),
    ],
)
async def test_defines_checks_the_stored_qualifier(written: str, verdict: str) -> None:
    repo = AsyncMock(spec=CodeRepo)
    rows = [
        dict(name="run", qualified_name="lib.Job::Outer.Job.run", kind="function"),
        dict(name="daily", qualified_name="mod::schema.daily", kind="table"),
    ]
    repo.live_symbols_for_path.side_effect = [
        [],
        [dict(row, tier="treesitter", start_line=i) for i, row in enumerate(rows, 1)],
    ]
    repo.live_files_for_path.return_value = [{"symbol_count": 2, "index_error": ""}]
    claim = CodeVerifyInput(kind="defines", subject="file", object=written)
    out = await verify._verify(claim, repo, "o", "n")
    assert out.verdict == verdict
    if verdict == "confirmed":
        assert (
            out.evidence[0]["qualified_name"]
            == rows[1 if "daily" in written else 0]["qualified_name"]
        )


@pytest.mark.parametrize(
    ("target", "body", "reason"),
    [
        ("lib.Job::Job.run", "job.run();", "no_edge_name_mentioned"),
        ("Job.run", "run();", "no_edge_name_mentioned"),
        ("lib.Job::Job.$run", "Job.$run();", "no_edge_name_mentioned"),
        ("Job.$run", "$run();", "no_edge_name_mentioned"),
        ("lib.Job::Job.run$", "worker.run$();", "no_edge_name_mentioned"),
        ("lib.Job::Job.$run", "Job.$runner();", "no_edge_no_mention"),
        ("lib.Job::Job.run", "runner();", "no_edge_no_mention"),
    ],
)
async def test_call_mention_needs_only_the_method_name(
    target: str, body: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = AsyncMock(spec=CodeRepo)
    source = dict(qualified_name="Main::start", symbol_id="s", tier="scip", path="Main.java")
    leaf = target.rsplit(".", 1)[-1]
    obj = dict(qualified_name=f"lib.Job::Job.{leaf}", symbol_id="t", name=leaf, tier="treesitter")
    repo.symbols_by_name.side_effect = [[source], [obj]]
    repo.edges_for_symbols.return_value = []
    monkeypatch.setattr(verify, "dispatch_boundaries", AsyncMock(return_value={}))
    monkeypatch.setattr(verify, "_subject_bodies", AsyncMock(return_value=([body], True)))
    claim = CodeVerifyInput(kind="calls", subject="Main::start", object=target)
    out = await verify._verify(claim, repo, "o", "n")
    assert out.reason == reason
    assert out.verdict == ("refuted" if reason == "no_edge_no_mention" else "not_established")
    assert f"`{leaf}`" in out.explanation
