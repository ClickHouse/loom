"""The commit a batch's parts name is the one the watermark moves to, so it obeys the
rule the record's commit_sha does: 7 to 64 hex characters. Parts that name anything
else, even text that starts with the record's id, fail the batch before any row; parts
that name the record's id, or spell its abbreviated id out in full, apply and move the
watermark to the longer spelling."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.app.index import scip_delta as sd
from server.code.workers import scip_apply as w
from tests.unit.scip_apply_fakes import FakeApplyRepo, pending_batch

_FULL = "1a9b52f71cfa5805c2fca4165cefbbb3b9c92d7b"
_SHORT = _FULL[:12]


def _run_one(monkeypatch, named: str) -> tuple[w.CodeScipApplyResult, FakeApplyRepo, list]:
    """One scip-python batch whose record names `_SHORT` and whose parts name `named`,
    through the real parse; the apply records the commit that reached it."""
    batch = pending_batch("code-py", "b1")
    batch["commit_sha"] = _SHORT
    payload = sd.ScipDelta(commit=named).model_dump_json()
    repo = FakeApplyRepo([batch], {"b1": payload})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []

    async def record(repo_, org, ns, delta, **_):
        applied.append(delta.commit)
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", record)
    result = w.CodeScipApplyResult()
    return result, repo, applied


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [f"{_SHORT}-dirty", f"{_SHORT} --output=x", f"{_FULL}z"])
async def test_parts_that_name_no_commit_id_fail_the_batch_before_any_row(
    monkeypatch, named: str
) -> None:
    """The prefix compare alone would read `<id>-dirty` as the record's id spelled out:
    the watermark would hold a value no harness can take as a base."""
    result, repo, applied = _run_one(monkeypatch, named)
    await w._run(result)
    assert result.batches_failed == 1, result
    assert "7..64 hex characters" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-py", "b1", "failed")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("named", "want"), [(_FULL, _FULL), (_FULL.upper(), _FULL), (f" {_SHORT} ", _SHORT)]
)
async def test_parts_that_name_the_record_s_id_apply_at_the_longer_spelling(
    monkeypatch, named: str, want: str
) -> None:
    """The full id in either case moves the watermark to it; the record's own id,
    padded, moves it to that id."""
    result, repo, applied = _run_one(monkeypatch, named)
    await w._run(result)
    assert (result.batches_applied, result.errors) == (1, [])
    assert applied == [want]
    assert repo.states == [("code-py", "scip_commit_py", want)]
