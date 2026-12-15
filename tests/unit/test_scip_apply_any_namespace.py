"""The apply worker serves every namespace holding a complete
pending batch, not only the registry's, in one statement."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.workers import scip_apply as w


def _batch(ns: str, batch_id: str) -> dict:
    return {
        "org": "clickhouse",
        "namespace": ns,
        "batch_id": batch_id,
        "commit_sha": b"c" * 40,
        "base_sha": b"\x00" * 40,
        "total_parts": 1,
        "producer": "scip-python",
        "created_at": None,
    }


class _Repo:
    def __init__(self, batches: list[dict], payloads: dict[str, str] | None = None) -> None:
        self.batches = batches
        self.payloads = payloads or {}  # batch_id -> its one part's payload
        self.polls: list[dict] = []
        self.upserts: list[tuple[str, str, str]] = []
        self.states: list[tuple[str, str, str]] = []
        self.states_at: list[tuple[str, object]] = []
        self.fail_mark: set[str] = set()

    async def pending_scip_batches(self, **kw):
        self.polls.append(kw)
        return self.batches

    async def scip_parts(self, org, ns, batch_id):
        payload = self.payloads.get(batch_id, '{"commit": "' + "c" * 40 + '"}')
        return [{"seq": 0, "payload": payload, "payload_hash": b""}]

    async def upsert_scip_batch(self, org, ns, batch_id, **kw):
        if kw["status"] == "failed" and batch_id in self.fail_mark:
            raise RuntimeError("insert timed out")
        self.upserts.append((ns, batch_id, kw["status"]))

    async def set_state(self, org, ns, key, value, detail="", at=None):
        self.states.append((ns, key, value))
        self.states_at.append((key, at))


def _patch(monkeypatch, repo, *, apply=None) -> None:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=3, symbols_new=2, edges_new=1)

    monkeypatch.setattr(sd, "apply_delta", apply or fake_apply)


@pytest.mark.asyncio
async def test_an_unregistered_namespaces_batch_is_applied_from_one_poll(monkeypatch):
    repo = _Repo([_batch("code-oss-fastapi", "b1")])
    _patch(monkeypatch, repo)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert repo.polls == [{"per_namespace": 3, "refused": []}], "one statement for every namespace"
    assert repo.upserts == [("code-oss-fastapi", "b1", "applied")]
    assert repo.states and repo.states[0][:2] == ("code-oss-fastapi", "scip_commit_py")
    assert result.batches_applied == 1 and result.files == 3


@pytest.mark.asyncio
async def test_a_failed_failure_mark_does_not_stop_the_next_batch(monkeypatch):
    repo = _Repo([_batch("ns-a", "bad"), _batch("ns-b", "good")])
    repo.fail_mark = {"bad"}

    async def apply(repo_, org, ns, delta, **_):
        if ns == "ns-a":
            raise ValueError("corrupt delta")
        return SimpleNamespace(files=1, symbols_new=0, edges_new=0)

    _patch(monkeypatch, repo, apply=apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert repo.upserts == [("ns-b", "good", "applied")]
    assert result.batches_failed == 1 and result.batches_applied == 1


def test_the_poll_caps_batches_per_namespace_in_the_statement() -> None:
    import inspect

    from server.code.store.index.scip_staging import ScipStagingMixin

    src = inspect.getsource(ScipStagingMixin.pending_scip_batches)
    assert "LIMIT {per_ns:UInt32} BY b.org, b.namespace" in src
    assert "parts.org = b.org AND parts.namespace = b.namespace" in src


def _delta(version: int, commit: str, **fields: object) -> str:
    """A serialized delta, as the converter uploads it."""
    from server.code.app.index.scip_delta import ScipDelta

    return ScipDelta(delta_version=version, commit=commit, **fields).model_dump_json()


def _applying(monkeypatch, applied: list) -> None:
    """The real delta parse and version gate; the apply records what reached it."""
    import server.code.app.index.scip_delta as sd

    async def record(repo_, org, ns, delta, *, tier, **_):
        applied.append((ns, delta.delta_version, delta.commit, tier))
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "producer,version,key,tier",
    [
        ("scip-jvm", 3, "scip_commit_jvm", "jvm"),
        ("scip-java", 3, "scip_commit_jvm", "jvm"),
        ("scip-clang", 1, "scip_commit", "clang"),
        ("scip-clang", 2, "scip_commit", "clang"),  # it lists skipped files
        ("scip-python", 1, "scip_commit_py", "python"),
    ],
)
async def test_each_delta_version_applies_and_advances_only_its_producer_s_watermark(
    monkeypatch, producer: str, version: int, key: str, tier: str
) -> None:
    """The JVM producer writes version 3 deltas: a build that applies versions 1 and
    2 only refuses them during a rolling upgrade, so it cannot advance the C++
    watermark on a batch it would apply as C++. This build applies each version
    and keys the watermark and the tier by producer."""
    batch = _batch("code-x", "b1")
    batch["producer"] = producer
    commit = w._fixed_str(batch["commit_sha"])
    repo = _Repo([batch], {"b1": _delta(version, commit)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert (result.batches_applied, result.errors) == (1, [])
    assert applied == [("code-x", version, commit, tier)]
    assert repo.states == [("code-x", key, commit)]
    assert repo.states_at == [(key, None)]  # no indexed_at: the apply time stands


@pytest.mark.asyncio
async def test_a_mixed_build_poll_applies_v1_and_v3_batches_without_crossing_watermarks(
    monkeypatch,
) -> None:
    """One poll holds a version-1 C++ batch and a version-3 JVM batch: each applies
    at its own version and tier and advances only its own key, so a mixed rollout
    cannot let the JVM batch move the C++ watermark."""
    v1 = _batch("code-cpp", "b1")
    v1["producer"] = "scip-clang"
    v3 = _batch("code-jvm", "b2")
    v3["producer"] = "scip-jvm"
    v3["commit_sha"] = b"d" * 40
    repo = _Repo([v1, v3], {"b1": _delta(1, "c" * 40), "b2": _delta(3, "d" * 40)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert (result.batches_applied, result.errors) == (2, [])
    assert applied == [("code-cpp", 1, "c" * 40, "clang"), ("code-jvm", 3, "d" * 40, "jvm")]
    assert repo.states == [
        ("code-cpp", "scip_commit", "c" * 40),
        ("code-jvm", "scip_commit_jvm", "d" * 40),
    ]


@pytest.mark.asyncio
async def test_a_delta_version_this_build_does_not_know_fails_without_an_apply(
    monkeypatch,
) -> None:
    batch = _batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    repo = _Repo([batch], {"b1": _delta(4, "c" * 40)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_failed == 1 and "unsupported delta_version 4" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-jvm", "b1", "failed")]


@pytest.mark.asyncio
async def test_a_delta_s_indexed_at_is_the_watermark_s_time(monkeypatch) -> None:
    """A fast-tier file rewritten for a later commit while the build ran must read as
    stale: the watermark's time is the delta's indexed_at, when the fast tier reached
    the indexed commit, not the apply time."""
    from datetime import UTC, datetime

    batch = _batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    reached = 1_760_000_000
    repo = _Repo([batch], {"b1": _delta(3, "c" * 40, indexed_at=reached)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    _applying(monkeypatch, [])
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    assert repo.states == [("code-jvm", "scip_commit_jvm", "c" * 40)]
    assert repo.states_at == [
        ("scip_commit_jvm", datetime.fromtimestamp(reached, tz=UTC).replace(tzinfo=None))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed_at", ["-1", "4294967296", "100000000000000000000", '"soon"'])
async def test_an_indexed_at_the_watermark_column_cannot_hold_fails_before_any_row(
    monkeypatch, indexed_at: str
) -> None:
    """The watermark's time is a DateTime: a value outside its range fails the batch
    at the parse, before the apply writes a row or the watermark moves, instead of
    after the rows landed."""
    batch = _batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    payload = '{"delta_version": 3, "commit": "' + "c" * 40 + '", "indexed_at": ' + indexed_at + "}"
    repo = _Repo([batch], {"b1": payload})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    applied: list = []
    _applying(monkeypatch, applied)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_failed == 1 and "(at indexed_at)" in result.errors[0]
    assert applied == [] and repo.states == []
    assert repo.upserts == [("code-jvm", "b1", "failed")]


@pytest.mark.asyncio
async def test_an_indexed_at_past_the_apply_time_writes_the_apply_time(monkeypatch) -> None:
    """A watermark dated ahead would read every fast-tier write until then as
    current: a later indexed_at than the apply is the apply time."""
    from datetime import UTC, datetime

    batch = _batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    ahead = int(datetime(2100, 1, 1, tzinfo=UTC).timestamp())
    repo = _Repo([batch], {"b1": _delta(3, "c" * 40, indexed_at=ahead)})
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    _applying(monkeypatch, [])
    before = datetime.now(UTC).replace(tzinfo=None)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    ((key, at),) = repo.states_at
    assert key == "scip_commit_jvm" and before <= at <= datetime.now(UTC).replace(tzinfo=None)
