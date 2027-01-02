"""An upload may send a pending batch's parts again under its ID while the apply worker has
it. The worker moves no watermark and records nothing for parts replaced since it read
them, and a watermark it moved before it saw them goes back. Its own record takes the
version past the one it read, so an upload's record written since stays the newest. A batch
whose parts no apply takes fails even when its tier's `applying_key` names it, or the
tier's later batches would wait for it until it expires."""

from __future__ import annotations

import hashlib
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import scip_delta as sd
from server.code.workers import scip_apply as w
from server.core.errors import BackendUnavailableError
from tests.unit.scip_apply_fakes import FakeApplyRepo, pending_batch

_WATERMARK = "scip_commit_py"
_KEY = f"{_WATERMARK}_applying"


class _VersionedRepo(FakeApplyRepo):
    """The fake store, whose batch record holds a version, and which keeps the version each
    record the worker writes is put past."""

    version = 7

    def __init__(self, batches: list[dict], payloads: dict[str, str] | None = None) -> None:
        super().__init__(batches, payloads)
        self.past: list[tuple[str, Any]] = []

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, Any] | None:
        record = await super().get_scip_batch(org, ns, batch_id)
        return None if record is None else {**record, "version": self.version}

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: Any) -> None:
        await super().upsert_scip_batch(org, ns, batch_id, **kw)
        self.past.append((kw["status"], kw.get("past")))

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        """The stale marks of a failed apply's files."""


def _payload(name: str) -> str:
    return sd.ScipDelta(commit="c" * 40, files=[sd.ScipFile(path=f"{name}.py")]).model_dump_json()


async def _pass(monkeypatch: pytest.MonkeyPatch, repo: FakeApplyRepo, apply: Any) -> Any:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(sd, "apply_delta", apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [True, False])
async def test_parts_replaced_while_they_applied_move_no_watermark(
    monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    repo = _VersionedRepo([pending_batch("code-x", "b1")], {"b1": _payload("old")})

    async def apply(*_args: Any, **_kw: Any) -> Any:
        if replaced:
            repo.payloads["b1"] = _payload("new")
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_held, result.batches_applied) == ((1, 0) if replaced else (0, 1))
    assert bool(repo.states) is not replaced
    assert repo.past == ([] if replaced else [("applied", 7)])
    assert repo.applying[_KEY] == ("b1" if replaced else "")  # a claim waits for its rows


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False], ids=["moved-before", "first-build"])
@pytest.mark.parametrize("read", ["replaced", "unread"])
async def test_parts_replaced_as_their_move_lands_take_the_watermark_back(
    monkeypatch: pytest.MonkeyPatch, read: str, held: bool
) -> None:
    """An upload replaces the part after the apply's last read of it and before the
    watermark moves, or the read after the move gets no answer. The watermark's row is put
    back as it was, its time and detail too, the batch stays pending with its record as the
    upload wrote it, and the tier's key still names the attempt, by which the next pass
    marks what it wrote before it applies the parts stored then."""
    repo = _VersionedRepo([pending_batch("code-x", "b1")], {"b1": _payload("old")})
    before = {"value": "a" * 40, "detail": "its own", "updated_at": datetime(2026, 1, 1)}
    if held:
        repo.watermarks[_WATERMARK] = before
    hashes, publish, applied, marked = repo.scip_part_hashes, w._publish, [], []

    async def apply(_repo: Any, _org: str, _ns: str, delta: Any, **_kw: Any) -> Any:
        applied.append([f.path for f in delta.files])
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    async def unanswered(_batches: Any) -> Any:
        raise BackendUnavailableError("no answer")

    async def publishes(*args: Any, **kw: Any) -> bool:
        if read == "replaced":
            repo.payloads["b1"], repo.version = _payload("new"), repo.version + 2
        else:
            monkeypatch.setattr(repo, "scip_part_hashes", unanswered)
        return await publish(*args, **kw)

    async def marks(_repo: Any, _org: str, _ns: str, _watermark: str, named: Any) -> None:
        marked.append((named.batch_id, named.digest))

    monkeypatch.setattr("server.code.app.index.entry_lock.mark_unmoved_rows", marks)
    with monkeypatch.context() as patch:
        patch.setattr(w, "_publish", publishes)
        result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    cleared = {"value": "", "detail": "", "updated_at": None}
    assert repo.watermarks[_WATERMARK] == (before if held else cleared)
    assert (repo.past, repo.applying[_KEY]) == ([], "b1")
    first = w.parts_digest([hashlib.sha256(_payload("old").encode()).hexdigest()])

    monkeypatch.setattr(repo, "scip_part_hashes", hashes)
    assert (await _pass(monkeypatch, repo, apply)).batches_applied == 1
    assert repo.watermarks[_WATERMARK]["value"] == "c" * 40
    assert (repo.past, repo.applying[_KEY]) == ([("applied", repo.version)], "")
    replaced = read == "replaced"
    assert applied == [["old.py"], ["new.py" if replaced else "old.py"]]
    assert marked == ([("b1", first)] if replaced else [])


@pytest.mark.asyncio
async def test_a_batch_whose_parts_are_not_read_again_after_its_apply_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store does not answer the read of the stored parts after the apply: the batch is
    not recorded failed, its files not marked and its watermark not moved, and the next
    pass applies it."""
    repo = _VersionedRepo([pending_batch("code-x", "b1")], {"b1": _payload("old")})
    marks: list[dict[str, str]] = []
    hashes = repo.scip_part_hashes
    applies = unanswered = 0

    async def read(batches: Any) -> Any:
        nonlocal unanswered
        if applies and not unanswered:
            unanswered += 1
            raise BackendUnavailableError("no answer")
        return await hashes(batches)

    async def marked(_org: str, _ns: str, rows: dict[str, str]) -> None:
        marks.append(rows)

    async def apply(*_args: Any, **_kw: Any) -> Any:
        nonlocal applies
        applies += 1
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    monkeypatch.setattr(repo, "scip_part_hashes", read)
    monkeypatch.setattr(repo, "set_states", marked)
    result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert (unanswered, marks, repo.states, repo.past) == (1, [], [], [])
    result = await _pass(monkeypatch, repo, apply)
    assert (applies, result.batches_applied) == (2, 1)
    assert repo.past == [("applied", 7)]


@pytest.mark.asyncio
async def test_a_batch_whose_parts_the_store_does_not_answer_for_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is recorded for one read of the parts that got no answer, and the next pass
    applies the batch."""
    repo = _VersionedRepo([pending_batch("code-x", "b1")], {"b1": _payload("old")})
    parts, answers = repo.scip_parts, [False]

    async def read(*args: Any) -> Any:
        if answers:
            answers.pop()
            raise BackendUnavailableError("no answer")
        return await parts(*args)

    async def apply(*_args: Any, **_kw: Any) -> Any:
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    monkeypatch.setattr(repo, "scip_parts", read)
    result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_held, result.batches_failed, repo.past) == (1, 0, [])
    assert (await _pass(monkeypatch, repo, apply)).batches_applied == 1


@pytest.mark.asyncio
async def test_a_batch_that_lost_a_part_since_the_poll_waits_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poll saw three parts, and both reads after it find the first and the last, which
    join into a delta of no file: the batch is not applied as one and not recorded failed.
    Once its second part is stored again, a pass applies the file it holds."""
    file = sd.ScipFile(
        path="a.ts", symbols=[sd.ScipSymbol(qualified_name="a.ts::f", line_start=1, line_end=2)]
    )
    whole = sd.ScipDelta(commit="c" * 40, files=[file]).model_dump_json()
    held = file.model_dump_json()
    start, _, end = whole.partition(held)
    assert sd.ScipDelta.model_validate_json(start + end).files == []
    stored = {0: start, 2: end}
    repo = _VersionedRepo([{**pending_batch("code-x", "b1"), "total_parts": 3}])
    applied: list[list[str]] = []

    async def parts(*_args: Any) -> list[dict[str, Any]]:
        return [
            {"seq": seq, "payload": text, "payload_hash": hashlib.sha256(text.encode()).hexdigest()}
            for seq, text in sorted(stored.items())
        ]

    async def apply(_repo: Any, _org: str, _ns: str, delta: Any, **_kw: Any) -> Any:
        applied.append([f.path for f in delta.files])
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    monkeypatch.setattr(repo, "scip_parts", parts)
    monkeypatch.setattr(repo, "scip_part_hashes", parts)
    result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    assert (applied, repo.states, repo.past) == ([], [], [])
    stored[1] = held
    assert (await _pass(monkeypatch, repo, apply)).batches_applied == 1
    assert applied == [["a.ts"]]


@pytest.mark.asyncio
async def test_a_failed_record_is_past_the_one_the_worker_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _VersionedRepo([pending_batch("code-x", "b1")], {"b1": _payload("old")})

    async def apply(*_args: Any, **_kw: Any) -> Any:
        repo.version = 9  # an upload's record, written since
        raise RuntimeError("the apply failed")

    result = await _pass(monkeypatch, repo, apply)
    assert result.batches_failed == 1
    assert repo.past == [("failed", 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["{", _payload("x").replace("c" * 40, "d" * 40)])
async def test_a_named_batch_whose_parts_no_apply_takes_is_recorded_failed(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """The fake's parts hold no stamp, as parts stored long ago: none may still land."""
    repo = _VersionedRepo(
        [pending_batch("code-x", "b1"), pending_batch("code-x", "b2")],
        {"b1": payload, "b2": _payload("later")},
    )
    repo.applying[_KEY] = "b1"

    async def apply(*_args: Any, **_kw: Any) -> Any:
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    async def marked(*_args: Any) -> None:
        """The later batch marks what the first attempt wrote; the store's tests read it."""

    monkeypatch.setattr("server.code.app.index.entry_lock.mark_unmoved_rows", marked)
    result = await _pass(monkeypatch, repo, apply)
    assert (result.batches_failed, result.batches_applied) == (1, 1)
    assert [(b, s) for _, b, s in repo.upserts] == [("b1", "failed"), ("b2", "applied")]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_an_unread_batch_before_it_holds_the_move_and_fails_a_job_s_run(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The batch whose record a move takes may have been replaced where its parts cannot be
    read. The batch stays pending; a job's run fails, which counts toward its cap."""
    from server.code.domain.index.compiler_tiers import MovedAttempt

    async def unread(*_args: Any) -> bool:
        raise BackendUnavailableError("the store does not answer")

    monkeypatch.setattr(w, "replaced", unread)
    monkeypatch.setattr(w.pg, "enabled", lambda: authority == "postgres")
    over = MovedAttempt("b0", "0" * 64, 1, "a" * 40)
    taken = w._record_taken(FakeApplyRepo([]), pending_batch("code-x", "b1"), "python", over)
    if authority == "postgres":
        with pytest.raises(BackendUnavailableError):
            await taken
    else:
        assert await taken is False
