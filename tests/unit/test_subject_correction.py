"""A correction or undo of a subject the cosine threshold does not reach.

The two sentences embed far apart, so the conflict threshold never sees the stored
value. The subject phrase does. A correction supersedes it. An undo restores it.
A different subject is left alone, and a pair already at the threshold keeps the
namespace policy's verdict.
"""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app import conflicts as cf
from server.memory.domain.conflicts import ConflictPeer
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.subject_phrase import (
    again_value,
    correction_wording,
    explicit_correction,
    named_matches,
    named_subject,
    subject_phrase,
    undo_wording,
)


def _row(mid: str, key: str, value: str, dist: float) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "memory_key": key,
        "value": value,
        "pinned": 0,
        "namespace": "n",
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "run_id": "-",
        "dist": dist,
        "scope_tags": [],
        "valid_at": None,
    }


class _RowsCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "loom.conflict_allowlist" in sql:
            return []
        return self.rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return None


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> NS:
    e = NS(rows=[])
    e.ch = _RowsCH(e.rows)
    monkeypatch.setattr(cf, "get_client", lambda: e.ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: e.ch)

    async def thr(*a: Any, **k: Any) -> float:
        return 0.85

    async def dthr(*a: Any, **k: Any) -> float:
        return 0.97

    async def allow(*a: Any, **k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "_resolve_threshold", thr)
    monkeypatch.setattr(cf, "_resolve_duplicate_threshold", dthr)
    monkeypatch.setattr(cf, "_allowlisted_keys", allow)
    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    return e


async def _check(value: str) -> Any:
    return await cf.check_on_commit(
        org="o",
        namespace="n",
        agent="ag",
        memory_type="semantic",
        memory_key="new_key",
        new_value=value,
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        write_scope=EVERYWHERE_KEY,
    )


def test_subject_phrase_strips_a_correction_lead() -> None:
    assert subject_phrase("the cache region is osaka") == "the cache region"
    assert subject_phrase("correction: the cache region is now malmo") == "the cache region"
    assert subject_phrase("update: the cache region changed to malmo") == "the cache region"
    assert subject_phrase("the cache region no longer is osaka") == "the cache region"
    assert subject_phrase(json.dumps("the cache region is osaka")) == "the cache region"
    assert subject_phrase("it is osaka") == ""
    assert subject_phrase("the backup window is osaka") == "the backup window"
    assert correction_wording("actually the cache region is malmo")
    assert explicit_correction("correction: the cache region is now malmo")
    assert not explicit_correction("the cache region is now malmo")
    assert undo_wording("undo that, it is osaka again")
    assert named_subject("undo that, it is osaka again") == ""
    assert named_subject("revert the cache region") == "cache region"
    assert named_subject("go back to what we had for the cache region") == "cache region"
    assert again_value("undo that, it is osaka again") == "osaka"


@pytest.mark.parametrize(
    ("text", "subject"),
    [
        ("go back to what we had for the cache region", "cache region"),
        ("roll back the build target change", "build target"),
        ("put the cache region back the way it was", "cache region"),
        ("restore the cache region", "cache region"),
        ("revert that last primary shard change", "primary shard"),
        ("undo the build target change", "build target"),
        ("undo the last cache region correction", "cache region"),
        ("revert the previous build target update", "build target"),
        ("restore the latest primary shard edit", "primary shard"),
        ("revert the edit", "edit"),
        ("revert the change", "change"),
    ],
)
def test_an_undo_names_the_stored_subject(text: str, subject: str) -> None:
    assert undo_wording(text)
    assert named_subject(text) == subject
    assert not undo_wording("the cache region is osaka")


def test_a_fact_that_mentions_restore_is_not_an_undo() -> None:
    assert not undo_wording("the restore window is tuesday")
    assert not undo_wording("do not roll back the build target")
    assert not undo_wording("the cache region stayed the way it was yesterday")
    assert undo_wording("please restore the cache region")
    assert named_matches(
        named_subject("revert the last primary shard"),
        subject_phrase("the last primary shard is delta7"),
    )
    assert named_matches(
        named_subject("revert that last primary shard change"),
        subject_phrase("the primary shard is delta7"),
    )
    assert not named_matches(
        named_subject("roll back the build target change"),
        subject_phrase("the cache region is osaka"),
    )


@pytest.mark.asyncio
async def test_a_correction_supersedes_the_same_subject_below_the_threshold(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", "the cache region is osaka", dist=0.44))
    res = await _check("correction: the cache region is now malmo")
    assert res.verdict == "refines"
    assert [p.memory_id for p in res.refined_peers] == ["m-old"]
    assert res.refine_reason == "subject_correction"


@pytest.mark.asyncio
async def test_is_now_below_the_resolver_floor_supersedes(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", "the cache region is osaka", dist=0.44))
    res = await _check("the cache region is now malmo")
    assert res.verdict == "refines"
    assert [p.memory_id for p in res.refined_peers] == ["m-old"]


@pytest.mark.asyncio
async def test_an_explicit_correction_between_the_floors_supersedes(env: NS) -> None:
    # cosine 0.75: under the conflict threshold, above the resolver floor.
    env.rows.append(_row("m-old", "k-old", "the primary shard is delta7", dist=0.25))
    res = await _check("correction: the primary shard is now sigma2")
    assert res.verdict == "refines"
    assert [p.memory_id for p in res.refined_peers] == ["m-old"]


@pytest.mark.asyncio
async def test_is_now_between_the_floors_keeps_the_cosine_verdict(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", "the cache region is osaka", dist=0.25))
    res = await _check("the cache region is now malmo")
    assert res.verdict == "clear"
    assert res.refined_peers == []
    assert res.peers == []


@pytest.mark.asyncio
async def test_a_stored_json_string_is_the_same_subject(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", json.dumps("the cache region is osaka"), dist=0.44))
    res = await _check("correction: the cache region is now malmo")
    assert res.verdict == "refines"
    assert [p.memory_id for p in res.refined_peers] == ["m-old"]


@pytest.mark.asyncio
async def test_a_different_subject_is_not_superseded(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", "the backup window is osaka", dist=0.44))
    res = await _check("correction: the cache region is now malmo")
    assert res.verdict == "clear"
    assert res.refined_peers == []
    assert res.peers == []


@pytest.mark.asyncio
async def test_a_subject_peer_below_the_floor_is_not_read(env: NS) -> None:
    # cosine 0.40, under the 0.45 floor: the correction does not reach it.
    env.rows.append(_row("m-old", "k-old", "the cache region is osaka", dist=0.60))
    res = await _check("correction: the cache region is now malmo")
    assert res.verdict == "clear"
    assert res.refined_peers == []


@pytest.mark.asyncio
async def test_a_close_correction_keeps_the_policy_verdict(env: NS) -> None:
    env.rows.append(_row("m-old", "k-old", "the cache region is osaka", dist=0.05))
    res = await _check("correction: the cache region is now malmo")
    assert res.verdict == "conflict"
    assert res.refined_peers == []


@pytest.mark.asyncio
async def test_an_undo_restores_the_superseded_value(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows.append(_row("m-live", "k-live", "the cache region is malmo", dist=0.44))
    pred = _row("m-old", "k-old", "the cache region is osaka", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-live"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    monkeypatch.setattr("server.memory.store.conflicts.superseded_matching_value", history)
    res = await _check("undo that, it is osaka again")
    assert res.verdict == "reverts"
    assert res.restore_peer is not None
    assert res.restore_peer.memory_id == "m-old"
    assert [p.memory_id for p in res.refined_peers] == ["m-live"]


@pytest.mark.asyncio
async def test_an_unnamed_undo_ignores_a_nearer_other_subject(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows.append(_row("m-other", "k-other", "the backup window is osaka", dist=0.20))
    env.rows.append(_row("m-live", "k-live", "the cache region is malmo", dist=0.44))
    pred = _row("m-old", "k-old", "the cache region is osaka", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-live"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    monkeypatch.setattr("server.memory.store.conflicts.superseded_matching_value", history)
    res = await _check("undo that, it is osaka again")
    assert res.verdict == "reverts"
    assert res.restore_peer is not None and res.restore_peer.memory_id == "m-old"
    assert [p.memory_id for p in res.refined_peers] == ["m-live"]


@pytest.mark.asyncio
async def test_an_unnamed_undo_follows_a_superseded_successor(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _row("m-dead", "k-dead", "the cache region is malmo", dist=0.44)
    dead["status"] = "superseded"
    dead["superseded_by"] = "m-live"
    env.rows.append(dead)
    pred = _row("m-old", "k-old", "the cache region is osaka", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-dead"
    live = _row("m-live", "k-live", "the cache region is tokyo", dist=0.0)
    live["status"] = "conflicted"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    async def head(_org: str, _ns: str, memory_id: str, **k: Any) -> dict[str, Any] | None:
        return live if memory_id == "m-live" else None

    monkeypatch.setattr("server.memory.store.conflicts.superseded_matching_value", history)
    monkeypatch.setattr("server.memory.store.conflicts.memory_head", head)
    res = await _check("undo that, it is osaka again")
    assert res.verdict == "reverts"
    assert [p.memory_id for p in res.refined_peers] == ["m-live"]


@pytest.mark.asyncio
async def test_an_unnamed_undo_stores_the_text_when_the_successor_is_gone(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    pred = _row("m-old", "k-old", "the cache region is osaka", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-gone"
    gone = _row("m-gone", "k-gone", "the cache region is malmo", dist=0.0)
    gone["status"] = "superseded"
    gone["tombstoned_at"] = "2026-01-01 00:00:00"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    async def head(*a: Any, **k: Any) -> dict[str, Any]:
        return gone

    monkeypatch.setattr("server.memory.store.conflicts.superseded_matching_value", history)
    monkeypatch.setattr("server.memory.store.conflicts.memory_head", head)
    res = await _check("undo that, it is osaka again")
    assert res.verdict == "clear"
    assert res.restore_peer is None


@pytest.mark.asyncio
async def test_a_subject_floor_row_does_not_mark_the_cosine_verdict(env: NS) -> None:
    far = _row("m-old", "k-old", "the cache region is osaka", dist=0.44)
    far["subject_reach_only"] = True
    res = await cf.check_on_commit(
        org="o",
        namespace="n",
        agent="ag",
        memory_type="semantic",
        memory_key="new_key",
        new_value="the weather is rain",
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        write_scope=EVERYWHERE_KEY,
        candidate_rows=[far],
    )
    assert res.verdict == "clear"
    assert not res.review and not res.peers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("undo", "live_value", "old_value"),
    [
        (
            "go back to what we had for the cache region",
            "the cache region is malmo",
            "the cache region is osaka",
        ),
        (
            "roll back the build target change",
            "the build target is west",
            "the build target is east",
        ),
        (
            "put the cache region back the way it was",
            "the cache region is malmo",
            "the cache region is osaka",
        ),
        (
            "restore the cache region",
            "the cache region is malmo",
            "the cache region is osaka",
        ),
        (
            "revert that last primary shard change",
            "the primary shard is sigma2",
            "the primary shard is delta7",
        ),
        (
            "undo the build target change",
            "the build target is west",
            "the build target is east",
        ),
        (
            "revert the last primary shard",
            "the last primary shard is sigma2",
            "the last primary shard is delta7",
        ),
    ],
)
async def test_undo_phrasings_restore_the_stored_subject(
    env: NS, monkeypatch: pytest.MonkeyPatch, undo: str, live_value: str, old_value: str
) -> None:
    env.rows.append(_row("m-live", "k-live", live_value, dist=0.44))
    pred = _row("m-old", "k-old", old_value, dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-live"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    monkeypatch.setattr("server.memory.store.conflicts.superseded_predecessors", history)
    res = await _check(undo)
    assert res.verdict == "reverts"
    assert res.restore_peer is not None
    assert res.restore_peer.memory_id == "m-old"
    assert [p.memory_id for p in res.refined_peers] == ["m-live"]


@pytest.mark.asyncio
async def test_a_later_fact_about_restore_is_not_a_revert(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows.append(_row("m-live", "k-live", "the restore window is friday", dist=0.44))
    pred = _row("m-old", "k-old", "the restore window is monday", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-live"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    monkeypatch.setattr("server.memory.store.conflicts.superseded_predecessors", history)
    res = await _check("the restore window is tuesday")
    assert res.verdict == "clear"
    assert res.restore_peer is None


@pytest.mark.asyncio
async def test_an_undo_of_another_subject_does_not_restore(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows.append(_row("m-live", "k-live", "the cache region is malmo", dist=0.44))
    pred = _row("m-old", "k-old", "the backup window is osaka", dist=0.0)
    pred["status"] = "superseded"
    pred["superseded_by"] = "m-live"

    async def history(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [pred]

    monkeypatch.setattr("server.memory.store.conflicts.superseded_predecessors", history)
    res = await _check("revert the cache region")
    assert res.verdict == "clear"
    assert res.restore_peer is None


@pytest.mark.asyncio
async def test_apply_revert_restores_then_retires_the_live_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    class _Out:
        restored = True
        version = 7
        memory_id = "m-old"

    async def restore(inp: Any) -> _Out:
        calls.append(("restore", inp.memory_key, inp.if_superseded_by, inp.only_if_superseded))
        return _Out()

    async def refines(**kw: Any) -> int:
        calls.append(
            (
                "refines",
                kw["new_memory_id"],
                [p.memory_id for p in kw["refined_peers"]],
                kw["reason"],
            )
        )
        return 1

    monkeypatch.setattr("server.memory.app.restore.handle_memory_restore", restore)
    monkeypatch.setattr(cf, "apply_refines", refines)
    old = ConflictPeer(
        memory_id="m-old",
        memory_key="k-old",
        similarity=1.0,
        pinned=False,
        canonical="",
        value="the cache region is osaka",
        agent="ag",
        user_id="u",
        session_id="s",
        namespace="n",
        superseded_by="m-live",
    )
    live = ConflictPeer(
        memory_id="m-live",
        memory_key="k-live",
        similarity=0.56,
        pinned=False,
        canonical="",
        value="the cache region is malmo",
        namespace="n",
    )
    version = await cf.apply_revert(org="o", namespace="n", restore=old, retire=[live])
    assert version == 7
    assert calls == [
        ("restore", "k-old", "m-live", True),
        ("refines", "m-old", ["m-live"], "subject_revert"),
    ]
