"""Unit tests for preserving conflict-review state and conflict_allowlist entries across
memory.consolidate and memory.consolidate_apply merges (#7386)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_admin import MemoryConsolidateInput
from server.memory.app import consolidate
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import definition_exceptions as def_exceptions_repo
from server.memory.store.rows import MemoryRow


async def _no_dest_decisions(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    return []


def _identity() -> MemoryConsolidateInput:
    return MemoryConsolidateInput(org="acme", namespace="team", agent="a", user_id="u")


def _memory_row(**overrides: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "m-1",
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": "k-1",
        "memory_type": "semantic",
        "value": "fact",
        "confidence": 1.0,
        "version": 1,
        "created_at": datetime(2026, 12, 25, 0, 0, 0, tzinfo=UTC).replace(tzinfo=None),
        "expires_at": None,
        "status": "active",
        "content_sha256": "sha-1",
        "redacted_at": None,
        "pinned": 0,
        "lock_mode": "",
        "lock_until": None,
        "tags": (),
    }
    base.update(overrides)
    return MemoryRow(**base)


def test_consolidation_rows_sql_excludes_conflicted_status() -> None:
    assert "m.status IN ('active', 'duplicate')" in consolidate._CONSOLIDATION_ROWS_SQL
    assert "'conflicted'" not in consolidate._CONSOLIDATION_ROWS_SQL


def test_held_since_protects_newly_conflicted_row() -> None:
    active_row = _memory_row(status="active", content_sha256="sha-1")
    conflicted_row = _memory_row(status="conflicted", content_sha256="sha-1")
    assert consolidate._held_since(active_row, "sha-1") is False
    assert consolidate._held_since(conflicted_row, "sha-1") is True


async def test_carry_forward_allowlist_preserves_valid_exemptions_and_skips_stale_or_self_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peers_by_key: dict[str, dict[str, tuple[str, str]]] = {
        # Self-pair with m-2 -> skipped
        # Valid hash-bound peer with z-peer (old_sha == sha-m1) -> refreshed to sha-canon
        # Key-level peer with a-peer -> preserved ("", "")
        # Stale hash-bound peer with stale-peer (old_sha != sha-m1) -> NOT revived
        # Incomplete hash pair with half-peer -> skipped
        # Divergent peer hash with div-peer (m-1 has sha-div-1, m-2 has sha-div-2) -> NOT widened
        # Hash-bound entry for kept-keylevel -> must NOT narrow kept's standing key-level exemption
        "m-1": {
            "m-2": ("sha-m1", "sha-m2"),
            "z-peer": ("sha-m1", "sha-z"),
            "a-peer": ("", ""),
            "stale-peer": ("sha-before-edit", "sha-stale"),
            "half-peer": ("sha-m1", ""),
            "div-peer": ("sha-m1", "sha-div-1"),
            "kept-keylevel": ("sha-m1", "sha-kl"),
        },
        "m-2": {
            "m-1": ("sha-m2", "sha-m1"),
            "a-peer": ("sha-m2", "sha-a"),
            "b-peer": ("sha-m2", "sha-b"),
            "div-peer": ("sha-m2", "sha-div-2"),
        },
        # Overwritten kept canonical key: refresh valid hash-bound entry, skip key-level
        "canon-key": {
            "kept-peer": ("sha-old-canon", "sha-kept"),
            "kept-stale": ("sha-older-canon", "sha-kept-stale"),
            "kept-keylevel": ("", ""),
        },
        # Unretired row -> must not be carried forward
        "m-3": {
            "unretired-peer": ("", ""),
        },
    }
    inserted: list[dict[str, Any]] = []

    async def fake_allowlisted_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        return peers_by_key.get(memory_key, {})

    async def fake_allowlist_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    async def fake_dest_decisions(
        org: str, namespace: str, keys: list[str], *, ch: Any = None
    ) -> list[dict[str, Any]]:
        if "canon-key" in keys and "kept-keylevel" in keys:
            return [
                {
                    "memory_key_a": "canon-key",
                    "memory_key_b": "kept-keylevel",
                    "content_sha256_a": "",
                    "content_sha256_b": "",
                    "confirmed_sha256_a": "",
                    "confirmed_sha256_b": "",
                }
            ]
        return []

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_allowlisted_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_allowlist_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", fake_dest_decisions)

    kept_row = {
        "memory_id": "id-kept",
        "memory_key": "canon-key",
        "namespace": "team",
        "content_sha256": "sha-old-canon",
    }
    cluster = [
        {"memory_id": "id-1", "memory_key": "m-1", "namespace": "team", "content_sha256": "sha-m1"},
        {"memory_id": "id-2", "memory_key": "m-2", "namespace": "team", "content_sha256": "sha-m2"},
        {"memory_id": "id-3", "memory_key": "m-3", "namespace": "team", "content_sha256": "sha-m3"},
        kept_row,
    ]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)

    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-1", "id-2"},
        kept=kept_row,
        canonical_key="canon-key",
        canonical_sha256="sha-canon",
        now_naive=now,
        namespace="team",
    )

    by_pair = {(r["memory_key_a"], r["memory_key_b"]): r for r in inserted}
    assert set(by_pair) == {
        ("a-peer", "canon-key"),
        ("b-peer", "canon-key"),
        ("canon-key", "kept-peer"),
        ("canon-key", "z-peer"),
    }
    # Divergent text-specific approvals must not widen to an unconditional exemption,
    # so a subsequent edit to div-peer (e.g. sha-div-3) is never exempted.
    assert ("canon-key", "div-peer") not in by_pair
    # Standing key-level exemption on kept canonical key must not be narrowed by m-1's hash pair.
    assert ("canon-key", "kept-keylevel") not in by_pair
    # Key-level exemption wins over hash-bound for a-peer
    assert by_pair[("a-peer", "canon-key")]["content_sha256_a"] == ""
    assert by_pair[("a-peer", "canon-key")]["content_sha256_b"] == ""
    # b-peer < canon-key: peer hash on a, canonical hash on b
    assert by_pair[("b-peer", "canon-key")]["content_sha256_a"] == "sha-b"
    assert by_pair[("b-peer", "canon-key")]["content_sha256_b"] == "sha-canon"
    # canon-key < z-peer: canonical hash on a, peer hash on b
    assert by_pair[("canon-key", "z-peer")]["content_sha256_a"] == "sha-canon"
    assert by_pair[("canon-key", "z-peer")]["content_sha256_b"] == "sha-z"
    # Overwritten kept canonical key's valid hash-bound approval is refreshed
    assert by_pair[("canon-key", "kept-peer")]["content_sha256_a"] == "sha-canon"
    assert by_pair[("canon-key", "kept-peer")]["content_sha256_b"] == "sha-kept"


async def test_retire_merged_carries_forward_allowlist_for_preview_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both direct consolidation and memory.consolidate_apply call `_retire_merged`, so
    saved-preview applies carry forward allowlist exemptions onto the canonical key."""
    from server.memory.app import set_chunks

    inserted: list[dict[str, Any]] = []

    async def fake_skipper(*args: Any, **kwargs: Any) -> Any:
        return lambda _row: False

    shas = {"id-food": ("dog_food", "sha-food"), "id-name": ("dog_name", "sha-name")}

    async def fake_write_versions(
        org: str, ids: list[str], builder: Any, *, skip: Any = None, **kwargs: Any
    ) -> None:
        for mid in ids:
            key, sha = shas[mid]
            row = _memory_row(memory_id=mid, memory_key=key, content_sha256=sha)
            if skip is None or not skip(row):
                builder(row)

    async def fake_noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        return {"z": ("", "")} if memory_key == "dog_food" else {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(consolidate.protection_gate, "skipper", fake_skipper)
    monkeypatch.setattr(consolidate.memory_repo, "write_versions_by_ids", fake_write_versions)
    monkeypatch.setattr(consolidate.memory_repo, "tombstone_embeddings_for_key", fake_noop)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks_fail_open", fake_noop)
    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    cluster = [
        {
            "memory_id": "id-food",
            "memory_key": "dog_food",
            "namespace": "team",
            "session_id": "-",
            "content_sha256": "sha-food",
        },
        {
            "memory_id": "id-name",
            "memory_key": "dog_name",
            "namespace": "team",
            "session_id": "-",
            "content_sha256": "sha-name",
        },
    ]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    retired = await consolidate._retire_merged(
        object(),
        _identity(),
        cluster,
        canonical_key="dog",
        canonical_sha256="sha-dog",
        now_naive=now,
        namespace="team",
    )
    assert set(retired.ids) == {"id-food", "id-name"}
    assert [(r["memory_key_a"], r["memory_key_b"]) for r in inserted] == [("dog", "z")]
    assert inserted[0]["content_sha256_a"] == ""
    assert inserted[0]["content_sha256_b"] == ""


async def test_carry_forward_allowlist_keeps_exemption_for_live_unretired_cluster_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a cluster member (`held`) stays live during retirement (e.g. pinned after the
    candidate read), a key-level exemption between a retired member (`old`) and `held`
    must be carried forward to `(held, summary)` instead of dropped as a self-pair."""
    inserted: list[dict[str, Any]] = []

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        return {"held": ("", "")} if memory_key == "old" else {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    cluster = [
        {"memory_id": "id-old", "memory_key": "old", "namespace": "team", "content_sha256": "s1"},
        {"memory_id": "id-held", "memory_key": "held", "namespace": "team", "content_sha256": "s2"},
    ]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-old"},
        canonical_key="summary",
        canonical_sha256="sha-summary",
        now_naive=now,
        namespace="team",
    )
    assert [(r["memory_key_a"], r["memory_key_b"]) for r in inserted] == [("held", "summary")]
    assert inserted[0]["content_sha256_a"] == ""
    assert inserted[0]["content_sha256_b"] == ""


async def test_carry_forward_allowlist_is_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("transient store error")

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", boom)

    cluster = [{"memory_id": "id-1", "memory_key": "m-1", "namespace": "team"}]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-1"},
        canonical_key="canon-key",
        canonical_sha256="sha-canon",
        now_naive=now,
        namespace="team",
    )


async def test_carry_forward_allowlist_preserves_standing_key_level_on_fresh_canonical_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when `kept` is absent (fresh `canon` key for this cluster), a standing key-level
    exemption on `(canon, z)` shared across the namespace must not be narrowed by a retired
    member's hash-bound exemption `(old, z)`."""
    inserted: list[dict[str, Any]] = []

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        if memory_key == "old":
            return {"z": ("sha-old", "sha-z")}
        return {}

    async def fake_dest_decisions(
        org: str, namespace: str, keys: list[str], *, ch: Any = None
    ) -> list[dict[str, Any]]:
        if "canon" in keys and "z" in keys:
            return [
                {
                    "memory_key_a": "canon",
                    "memory_key_b": "z",
                    "content_sha256_a": "",
                    "content_sha256_b": "",
                    "confirmed_sha256_a": "",
                    "confirmed_sha256_b": "",
                }
            ]
        return []

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", fake_dest_decisions)

    cluster = [
        {
            "memory_id": "id-old",
            "memory_key": "old",
            "namespace": "team",
            "content_sha256": "sha-old",
        }
    ]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-old"},
        kept=None,
        canonical_key="canon",
        canonical_sha256="sha-canon",
        now_naive=now,
        namespace="team",
    )
    assert inserted == []


async def test_carry_forward_allowlist_uses_target_namespace_for_derived_shadows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Derived shadow rows and shadow-stored summaries must read and write conflict
    allowlist entries under `target_of(namespace)`, matching `update.py`."""
    from server.core.naming import shadow_of

    shadow_ns = shadow_of("team")
    read_namespaces: list[tuple[str, str]] = []
    inserted: list[dict[str, Any]] = []

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        read_namespaces.append((namespace, memory_key))
        if namespace == "team" and memory_key == "old":
            return {"peer": ("", "")}
        return {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    cluster = [
        {
            "memory_id": "id-old",
            "memory_key": "old",
            "namespace": shadow_ns,
            "content_sha256": "sha-old",
        }
    ]
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-old"},
        canonical_key="summary",
        canonical_sha256="sha-summary",
        now_naive=now,
        namespace=shadow_ns,
    )
    assert all(ns == "team" for ns, _ in read_namespaces)
    assert [(r["namespace"], r["memory_key_a"], r["memory_key_b"]) for r in inserted] == [
        ("team", "peer", "summary")
    ]


async def test_carry_forward_allowlist_batch_reconciles_concurrent_cluster_merges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When two clusters concurrently retire `old -> canon` and `old2 -> canon2`, a
    standing exemption between `(old, old2)` must reconcile both endpoints to
    `(canon, canon2)` instead of producing orphaned `(canon, old2)` and `(old, canon2)`."""
    import asyncio

    inserted: list[dict[str, Any]] = []
    read_started = 0
    both_reading = asyncio.Event()

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        nonlocal read_started
        if memory_key in {"old", "old2"}:
            read_started += 1
            if read_started >= 2:
                both_reading.set()
        if memory_key == "old":
            return {"old2": ("", ""), "old2_h": ("sha-old", "sha-old2h")}
        if memory_key == "old2":
            return {"old": ("", "")}
        if memory_key == "old2_h":
            return {"old": ("sha-old2h", "sha-old")}
        return {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    entries = [
        consolidate._AllowlistCarry(
            sources=(
                {
                    "memory_id": "id-old",
                    "memory_key": "old",
                    "namespace": "team",
                    "content_sha256": "sha-old",
                },
            ),
            kept=None,
            canonical_key="canon",
            canonical_sha256="sha-canon",
            now_naive=now,
            namespace="team",
        ),
        consolidate._AllowlistCarry(
            sources=(
                {
                    "memory_id": "id-old2",
                    "memory_key": "old2",
                    "namespace": "team",
                    "content_sha256": "sha-old2",
                },
                {
                    "memory_id": "id-old2h",
                    "memory_key": "old2_h",
                    "namespace": "team",
                    "content_sha256": "sha-old2h",
                },
            ),
            kept=None,
            canonical_key="canon2",
            canonical_sha256="sha-canon2",
            now_naive=now,
            namespace="team",
        ),
    ]
    await consolidate._carry_forward_allowlist_batch(object(), _identity(), entries)
    assert [(r["memory_key_a"], r["memory_key_b"]) for r in inserted] == [("canon", "canon2")]
    assert inserted[0]["content_sha256_a"] == ""
    assert inserted[0]["content_sha256_b"] == ""


async def test_carried_text_specific_pair_exempts_peer_via_without_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carried text-specific hashes must use `sha256_value_json` over stored value text
    so `conflicts.without_exempt` actually exempts the unchanged peer after merge (and
    still flags the peer if its text later changes)."""
    from server.core.hashing import sha256_value, sha256_value_json
    from server.memory.app.conflicts import without_exempt

    old_text = "Dogs eat dry kibble."
    summary_text = "Dogs eat kibble."
    peer_text = "Dogs prefer wet food."
    old_conflict_sha = sha256_value_json(old_text)
    peer_conflict_sha = sha256_value_json(peer_text)
    inserted: list[dict[str, Any]] = []

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        if memory_key == "dog_food":
            return {"peer_diet": (old_conflict_sha, peer_conflict_sha)}
        return {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    cluster = [
        {
            "memory_id": "id-food",
            "memory_key": "dog_food",
            "namespace": "team",
            "value": old_text,
            # Stored column holds JSON-quoted sha256_value, which differs from sha256_value_json.
            "content_sha256": sha256_value(old_text),
        }
    ]
    canonical_row = {
        "memory_key": "dog",
        "value": summary_text,
        "content_sha256": sha256_value(summary_text),
    }
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    await consolidate._carry_forward_allowlist(
        object(),
        _identity(),
        cluster,
        retired_ids={"id-food"},
        canonical_key="dog",
        canonical_sha256=consolidate._conflict_value_sha256(canonical_row),
        now_naive=now,
        namespace="team",
    )
    assert len(inserted) == 1
    row = inserted[0]
    assert (row["memory_key_a"], row["memory_key_b"]) == ("dog", "peer_diet")
    # Build the allowlisted map as `allowlisted_peers(..., "dog")` serves it: (dog_sha, peer_sha).
    allowlisted = {"peer_diet": (row["content_sha256_a"], row["content_sha256_b"])}
    unchanged_peer = {"memory_key": "peer_diet", "value": peer_text}
    changed_peer = {"memory_key": "peer_diet", "value": "Dogs only eat steak."}
    assert without_exempt([unchanged_peer], allowlisted, summary_text) == []
    assert without_exempt([changed_peer], allowlisted, summary_text) == [changed_peer]


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_sibling_failure_still_carries_committed_allowlist_entries_before_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one cluster retires and queues an allowlist carry while a concurrent sibling
    raises an unexpected error, `handle_memory_consolidate` must wait for started merges
    to settle, flush the committed allowlist carries, and then propagate the exception."""
    import asyncio

    from tests.unit.test_memory_consolidate_handler import (
        _CH,
        _dog_and_cat_rows,
        _input,
        _PerCluster,
        _wire,
    )

    ch, llm = _CH(_dog_and_cat_rows()), _PerCluster()
    _wire(monkeypatch, ch, llm)

    dog_queued = asyncio.Event()
    real_retire = consolidate._retire_merged
    real_write = consolidate._write_canonical
    inserted: list[dict[str, Any]] = []

    async def spy_retire(*args: Any, **kwargs: Any) -> Any:
        out = await real_retire(*args, **kwargs)
        cluster = args[2]
        if any(r["memory_key"] == "dog_food" for r in cluster):
            dog_queued.set()
        return out

    async def failing_cat_write(*args: Any, **kwargs: Any) -> Any:
        cluster = args[3]
        if any(r["memory_key"] == "cat_food" for r in cluster):
            await asyncio.wait_for(dog_queued.wait(), timeout=5.0)
            raise RuntimeError("cat write boom")
        return await real_write(*args, **kwargs)

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        return {"z": ("", "")} if memory_key == "dog_food" else {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(consolidate, "_retire_merged", spy_retire)
    monkeypatch.setattr(consolidate, "_write_canonical", failing_cat_write)
    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    with pytest.raises(RuntimeError, match="cat write boom"):
        await consolidate.handle_memory_consolidate(_input())

    assert [(r["memory_key_a"], r["memory_key_b"]) for r in inserted] == [("dog", "z")]


async def test_carry_forward_preserves_confirmed_disagreement_on_clickhouse_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the ClickHouse store (real `loom.conflict_allowlist` schema and SQL), a
    confirmed disagreement on `(dog, peer)` must survive carrying a key-level exemption
    from `(old, peer)` onto `dog`, without turning the confirmation into an exemption."""
    import json
    import re

    from server.core import pg
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

    monkeypatch.setattr(pg, "enabled", lambda: False)
    t0 = datetime(2026, 12, 25, 12, 0, 0)
    t1 = datetime(2026, 12, 25, 12, 5, 0)
    t2 = datetime(2026, 12, 25, 12, 10, 0)
    conf_a, conf_b = "c" * 64, "d" * 64

    async def _exercise(ch: Any) -> None:
        await conflicts_repo.allowlist_insert(
            [
                {
                    "org": "acme",
                    "namespace": "team",
                    "memory_key_a": "old",
                    "memory_key_b": "peer",
                    "allowed_at": t0,
                    "allowed_by": "user:admin",
                    "reason": "key exemption on old",
                    "tombstoned_at": None,
                    "content_sha256_a": "",
                    "content_sha256_b": "",
                    "confirmed_sha256_a": "",
                    "confirmed_sha256_b": "",
                },
                {
                    "org": "acme",
                    "namespace": "team",
                    "memory_key_a": "dog",
                    "memory_key_b": "peer",
                    "allowed_at": t1,
                    "allowed_by": "user:admin",
                    "reason": "confirmed disagreement",
                    "tombstoned_at": None,
                    "content_sha256_a": "",
                    "content_sha256_b": "",
                    "confirmed_sha256_a": conf_a,
                    "confirmed_sha256_b": conf_b,
                },
            ],
            ch=ch,
        )
        cluster = [
            {
                "memory_id": "id-old",
                "memory_key": "old",
                "namespace": "team",
                "value": "old text",
                "content_sha256": "a" * 64,
            }
        ]
        await consolidate._carry_forward_allowlist(
            ch,
            _identity(),
            cluster,
            retired_ids={"id-old"},
            canonical_key="dog",
            canonical_sha256="b" * 64,
            now_naive=t2,
            namespace="team",
        )
        # Destination confirmation must remain intact and never become a key exemption.
        assert await conflicts_repo.allowlisted_peers("acme", "team", "dog", ch=ch) == {}
        [row] = await def_exceptions_repo.definition_exceptions(
            "acme", "team", ["dog", "peer"], ch=ch
        )
        assert (row["confirmed_sha256_a"], row["confirmed_sha256_b"]) == (conf_a, conf_b)
        assert (row["content_sha256_a"], row["content_sha256_b"]) == ("", "")

    if CLICKHOUSE is not None:
        with KeptCH(["CREATE DATABASE loom", ddl("conflict_allowlist")]) as ch:
            await _exercise(ch)
        return

    pytest.importorskip("chdb")
    from chdb import session as chdb_session

    sess = chdb_session.Session()
    sess.query("CREATE DATABASE IF NOT EXISTS loom")
    sess.query(ddl("conflict_allowlist"))

    class _ChdbAdapter:
        async def insert(
            self, table: str, rows: list[dict[str, Any]], *, settings: Any = None
        ) -> None:
            if not rows:
                return
            cols = list(rows[0].keys())
            values_sql = []
            for r in rows:
                vals = []
                for c in cols:
                    v = r[c]
                    if v is None:
                        vals.append("NULL")
                    elif isinstance(v, datetime):
                        vals.append(f"'{v.strftime('%Y-%m-%d %H:%M:%S')}'")
                    else:
                        esc = str(v).replace("\\", "\\\\").replace("'", "\\'")
                        vals.append(f"'{esc}'")
                values_sql.append("(" + ", ".join(vals) + ")")
            sess.query(f"INSERT INTO {table} ({', '.join(cols)}) VALUES {', '.join(values_sql)}")

        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            def _lit(v: Any) -> str:
                if isinstance(v, str):
                    return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"
                if isinstance(v, list):
                    return "[" + ", ".join(_lit(x) for x in v) + "]"
                return str(v)

            p = params or {}
            bound = re.sub(r"\{(\w+):[^}]+\}", lambda m: _lit(p[m.group(1)]), sql)
            out = sess.query(bound, "JSON").data()
            return list(json.loads(out)["data"]) if out else []

    await _exercise(_ChdbAdapter())


async def test_carry_forward_preserves_confirmed_disagreement_on_postgres_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the Postgres authority (`pg_conflict_allowlist`), carrying a key-level
    exemption from `(old, peer)` onto `dog` must read and preserve an existing confirmed
    disagreement on `(dog, peer)` without touching ClickHouse."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.memory.store import pg_conflict_allowlist, refusals

    class _NoClickHouse:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"Postgres authority called ClickHouse ({name})")

    # In-memory table implementing pg_conflict_allowlist's UPSERT, peers(), and among().
    table: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    class _PgFake:
        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[Any]:
            yield self

        async def fetchval(self, sql: str, *args: Any) -> Any:
            assert sql == refusals._TRY_SHARED
            return True

        async def execute(self, sql: str, *args: Any) -> str:
            if sql.startswith(("SET LOCAL ", "SELECT pg_advisory_")):
                return "OK"
            assert sql == pg_conflict_allowlist.UPSERT
            cols = pg_conflict_allowlist.COLUMNS
            n = len(args[0])
            for i in range(n):
                row = {col: args[j][i] for j, col in enumerate(cols)}
                key = (row["org"], row["namespace"], row["memory_key_a"], row["memory_key_b"])
                existing = table.get(key)
                if existing is None or row["allowed_at"] >= existing["allowed_at"]:
                    table[key] = row
            return f"INSERT 0 {n}"

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            org, ns = args[0], args[1]
            if "memory_key_a = ANY($3::text[])" in sql:
                wanted = set(args[2])
                return sorted(
                    (
                        dict(r)
                        for r in table.values()
                        if r["org"] == org
                        and r["namespace"] == ns
                        and r["memory_key_a"] in wanted
                        and r["memory_key_b"] in wanted
                    ),
                    key=lambda r: (r["memory_key_a"], r["memory_key_b"]),
                )
            if "(memory_key_a = $3 OR memory_key_b = $3)" in sql:
                key = args[2]
                return [
                    dict(r)
                    for r in table.values()
                    if r["org"] == org
                    and r["namespace"] == ns
                    and (r["memory_key_a"] == key or r["memory_key_b"] == key)
                    and r["confirmed_sha256_a"] == ""
                    and r["confirmed_sha256_b"] == ""
                ]
            raise AssertionError(f"unexpected SQL: {sql}")

    fake_pg = _PgFake()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", fake_pg.transaction)
    monkeypatch.setattr(pg, "fetch", fake_pg.fetch)

    t0 = datetime(2026, 12, 25, 12, 0, 0)
    t1 = datetime(2026, 12, 25, 12, 5, 0)
    t2 = datetime(2026, 12, 25, 12, 10, 0)
    conf_a, conf_b = "c" * 64, "d" * 64

    await conflicts_repo.allowlist_insert(
        [
            {
                "org": "acme",
                "namespace": "team",
                "memory_key_a": "old",
                "memory_key_b": "peer",
                "allowed_at": t0,
                "allowed_by": "user:admin",
                "reason": "key exemption on old",
                "tombstoned_at": None,
                "content_sha256_a": "",
                "content_sha256_b": "",
                "confirmed_sha256_a": "",
                "confirmed_sha256_b": "",
            },
            {
                "org": "acme",
                "namespace": "team",
                "memory_key_a": "dog",
                "memory_key_b": "peer",
                "allowed_at": t1,
                "allowed_by": "user:admin",
                "reason": "confirmed disagreement",
                "tombstoned_at": None,
                "content_sha256_a": "",
                "content_sha256_b": "",
                "confirmed_sha256_a": conf_a,
                "confirmed_sha256_b": conf_b,
            },
        ],
        ch=_NoClickHouse(),
    )
    cluster = [
        {
            "memory_id": "id-old",
            "memory_key": "old",
            "namespace": "team",
            "value": "old text",
            "content_sha256": "a" * 64,
        }
    ]
    await consolidate._carry_forward_allowlist(
        _NoClickHouse(),
        _identity(),
        cluster,
        retired_ids={"id-old"},
        canonical_key="dog",
        canonical_sha256="b" * 64,
        now_naive=t2,
        namespace="team",
    )
    assert await conflicts_repo.allowlisted_peers("acme", "team", "dog", ch=_NoClickHouse()) == {}
    [row] = await def_exceptions_repo.definition_exceptions(
        "acme", "team", ["dog", "peer"], ch=_NoClickHouse()
    )
    assert (row["confirmed_sha256_a"], row["confirmed_sha256_b"]) == (conf_a, conf_b)
    assert (row["content_sha256_a"], row["content_sha256_b"]) == ("", "")


async def test_interrupted_apply_recovery_carries_unquoted_conflict_hash_for_without_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In `consolidate_apply._finish`, a stored summary whose `value_text` is empty must
    hash the unquoted summary `value` with `sha256_value_json` (matching direct apply and
    `conflicts.without_exempt`), never the JSON-quoted `stored_value_text` fallback."""
    from server.core.hashing import sha256_value, sha256_value_json
    from server.memory.api.models_admin import (
        ConsolidateApplyCluster,
        ConsolidateApplyMember,
        MemoryConsolidateApplyInput,
    )
    from server.memory.app import consolidate_apply, set_chunks
    from server.memory.app.conflicts import without_exempt

    old_text = "Dogs eat dry kibble."
    summary_text = "Dogs eat kibble."
    peer_text = "Dogs prefer wet food."
    old_conflict_sha = sha256_value_json(old_text)
    peer_conflict_sha = sha256_value_json(peer_text)
    inserted: list[dict[str, Any]] = []

    async def fake_skipper(*args: Any, **kwargs: Any) -> Any:
        return lambda _row: False

    async def fake_write_versions(
        org: str, ids: list[str], builder: Any, *, skip: Any = None, **kwargs: Any
    ) -> None:
        for mid in ids:
            row = _memory_row(
                memory_id=mid,
                memory_key="dog_food",
                value=old_text,
                content_sha256=sha256_value(old_text),
            )
            if skip is None or not skip(row):
                builder(row)

    async def fake_noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_peers(
        org: str, namespace: str, memory_key: str, *, ch: Any = None
    ) -> dict[str, tuple[str, str]]:
        if memory_key == "dog_food":
            return {"peer_diet": (old_conflict_sha, peer_conflict_sha)}
        return {}

    async def fake_insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(consolidate.protection_gate, "skipper", fake_skipper)
    monkeypatch.setattr(consolidate.memory_repo, "write_versions_by_ids", fake_write_versions)
    monkeypatch.setattr(consolidate.memory_repo, "tombstone_embeddings_for_key", fake_noop)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks_fail_open", fake_noop)
    monkeypatch.setattr(consolidate_apply, "_record", fake_noop)
    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", fake_peers)
    monkeypatch.setattr(conflicts_repo, "allowlist_insert", fake_insert)
    monkeypatch.setattr(conflicts_repo, "allowlist_unstorable", lambda *_: False)
    monkeypatch.setattr(def_exceptions_repo, "definition_exceptions", _no_dest_decisions)

    now = datetime(2026, 12, 25, 12, 0, 0)
    summary = _memory_row(
        memory_id="id-summary",
        memory_key="dog",
        value=summary_text,
        value_text="",
        content_sha256=sha256_value(summary_text),
    )
    sent = ConsolidateApplyCluster(
        cluster_hash="a" * 64,
        canonical_key="dog",
        canonical_value=summary_text,
        members=[
            ConsolidateApplyMember(
                memory_id="id-food",
                memory_key="dog_food",
                content_sha256=sha256_value(old_text),
            ),
            ConsolidateApplyMember(
                memory_id="id-summary",
                memory_key="dog",
                content_sha256=sha256_value("Dogs have names."),
            ),
        ],
    )
    previewed = {
        "id-food": {
            "memory_id": "id-food",
            "memory_key": "dog_food",
            "namespace": "team",
            "session_id": "-",
            "created_at": now,
            "value": old_text,
            "content_sha256": sha256_value(old_text),
        }
    }
    apply_in = MemoryConsolidateApplyInput(
        org="acme", namespace="team", agent="a", user_id="u", clusters=[sent]
    )
    from server.knowledge.domain import suites

    res = await consolidate_apply._finish(
        object(),
        apply_in,
        sent,
        summary,
        previewed,
        cover=consolidate_apply.suite_holds.Cover(suites.coverage([]), frozenset()),
        now=now,
        started=0.0,
    )
    assert res.status == consolidate_apply.APPLIED
    assert len(inserted) == 1
    row = inserted[0]
    allowlisted = {"peer_diet": (row["content_sha256_a"], row["content_sha256_b"])}
    unchanged_peer = {"memory_key": "peer_diet", "value": peer_text}
    changed_peer = {"memory_key": "peer_diet", "value": "Dogs only eat steak."}
    assert without_exempt([unchanged_peer], allowlisted, summary_text) == []
    assert without_exempt([changed_peer], allowlisted, summary_text) == [changed_peer]
