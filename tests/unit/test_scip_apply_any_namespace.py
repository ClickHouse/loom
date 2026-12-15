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
    def __init__(self, batches: list[dict]) -> None:
        self.batches = batches
        self.polls: list[dict] = []
        self.upserts: list[tuple[str, str, str]] = []
        self.states: list[tuple[str, str, str]] = []
        self.fail_mark: set[str] = set()

    async def pending_scip_batches(self, **kw):
        self.polls.append(kw)
        return self.batches

    async def scip_parts(self, org, ns, batch_id):
        return [{"seq": 0, "payload": "{}", "payload_hash": b""}]

    async def upsert_scip_batch(self, org, ns, batch_id, **kw):
        if kw["status"] == "failed" and batch_id in self.fail_mark:
            raise RuntimeError("insert timed out")
        self.upserts.append((ns, batch_id, kw["status"]))

    async def set_state(self, org, ns, key, value, detail="", at=None):
        self.states.append((ns, key, value))
        self.states_at = getattr(self, "states_at", []) + [(key, at)]


def _patch(monkeypatch, repo, *, apply=None) -> None:
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    monkeypatch.setattr(
        sd.ScipDelta,
        "model_validate_json",
        classmethod(lambda cls, payload: SimpleNamespace(delta_version=1)),
    )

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "producer,version,key",
    [
        ("scip-jvm", 2, "scip_commit_jvm"),
        ("scip-java", 2, "scip_commit_jvm"),
        ("scip-clang", 1, "scip_commit"),
        ("scip-python", 1, "scip_commit_py"),
    ],
)
async def test_a_version_2_batch_applies_and_advances_only_its_own_watermark(
    monkeypatch, producer: str, version: int, key: str
) -> None:
    """The JVM producer writes version 2 deltas: an older apply worker
    rejects them (its v1-only gate) during a mixed-version rollout, so it
    cannot advance the C++ watermark on a batch it does not understand.
    The new worker accepts both versions and keys the watermark by producer."""
    batch = _batch("code-x", "b1")
    batch["producer"] = producer
    repo = _Repo([batch])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    monkeypatch.setattr(
        sd.ScipDelta,
        "model_validate_json",
        classmethod(lambda cls, payload, v=version: SimpleNamespace(delta_version=v)),
    )

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", fake_apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    assert repo.states_at[0][1] is None  # no indexed_at: the apply time stands
    assert repo.states == [("code-x", key, w._fixed_str(batch["commit_sha"]))]


@pytest.mark.asyncio
async def test_a_mixed_build_poll_orders_v1_and_v2_batches_without_crossing_watermarks(
    monkeypatch,
) -> None:
    """A new worker polls one queue holding both a v1 batch from an older
    producer and a v2 JVM batch: each applies and advances only its own key,
    so a mixed rollout cannot let the JVM batch move the C++ watermark."""
    v1 = _batch("code-cpp", "b1")  # producer scip-python in the helper, override
    v1["producer"] = "scip-clang"
    v2 = _batch("code-jvm", "b2")
    v2["producer"] = "scip-jvm"
    repo = _Repo([v1, v2])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    versions = {"b1": 1, "b2": 2}

    def validate(payload, version=None):
        return SimpleNamespace(delta_version=versions[payload or "b1"])

    monkeypatch.setattr(
        sd.ScipDelta,
        "model_validate_json",
        classmethod(
            lambda cls, payload: SimpleNamespace(delta_version=versions.get(str(payload), 1))
        ),
    )

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", fake_apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 2
    assert ("code-cpp", "scip_commit", w._fixed_str(v1["commit_sha"])) in repo.states
    assert ("code-jvm", "scip_commit_jvm", w._fixed_str(v2["commit_sha"])) in repo.states
    assert not any(k == "scip_commit" and ns == "code-jvm" for ns, k, _ in repo.states)


@pytest.mark.asyncio
async def test_a_delta_written_while_the_build_ran_advances_the_watermark_at_build_start(
    monkeypatch,
) -> None:
    """A fast-tier file written WHILE a compiler-tier build runs must read as
    stale, not current. The watermark's time is the build's start time
    (delta.indexed_at), not the apply time."""

    batch = _batch("code-jvm", "b1")
    batch["producer"] = "scip-jvm"
    repo = _Repo([batch])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    build_start = 1_760_000_000  # a build that started then
    monkeypatch.setattr(
        sd.ScipDelta,
        "model_validate_json",
        classmethod(lambda cls, payload: SimpleNamespace(delta_version=2, indexed_at=build_start)),
    )

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", fake_apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    # the watermark's `at` is the build's start time, not the apply time
    from datetime import UTC, datetime

    assert repo.states[0][2] == w._fixed_str(batch["commit_sha"])
    assert repo.states_at[0][1] == datetime.fromtimestamp(build_start, tz=UTC).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_a_delta_without_indexed_at_writes_the_apply_time(monkeypatch) -> None:
    """An older delta carries no indexed_at; the watermark keeps the apply
    time (the apply is the freshest signal it has)."""
    batch = _batch("code-x", "b1")
    batch["producer"] = "scip-python"
    repo = _Repo([batch])
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    import server.code.app.index.scip_delta as sd

    monkeypatch.setattr(
        sd.ScipDelta,
        "model_validate_json",
        classmethod(lambda cls, payload: SimpleNamespace(delta_version=1, indexed_at=0)),
    )

    async def fake_apply(repo_, org, ns, delta, **_):
        return SimpleNamespace(files=0, symbols_new=0, edges_new=0)

    monkeypatch.setattr(sd, "apply_delta", fake_apply)
    result = w.CodeScipApplyResult()
    await w._run(result)
    assert result.batches_applied == 1
    assert repo.states_at[0][1] is None  # no indexed_at: the apply time stands
