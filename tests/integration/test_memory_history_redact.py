"""memory.history + memory.redact through the HTTP wire.

This file pins these ops at the SDK level so the transport + auth +
canonicalization stay covered.

Covered:
  - history returns all live versions newest-first, including
    tombstoned and redacted rows (no FINAL collapse)
  - redact on the live head is refused (refused_head=True)
  - redact on a historical row scrubs the value, sets redacted_at,
    preserves the timeline entry
  - history reflects the redact (value scrubbed, redacted_at populated)
  - a redact scrubs the shared copy of its text, unless the live head holds it again
  - a redact deletes the operands stated beside its version's text, unless the live head
    holds that text, and the aggregate counts the rest
  - a redact of a version an expiry anonymized keeps the reason the expiry stamped
  - under the ClickHouse authority the history scrub redacts the versions below the one
    an `anonymize` expiry wrote, in the store, and no version of another key
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("history-redact")
_SECRET = {"note": "the vault code is 4417"}

# No flaky-rerun marker. CH Cloud's default async_insert can buffer rows for ~1s
# before they're visible to subsequent SELECTs; memory.set fires fast and
# memory.history/get read back via a separate query path. Rather than rerun the
# whole test, every read-after-write below polls via eventually() until the
# expected state (version count, then the redaction mutation) is visible.


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client
    from server.embedding import embedder as _embedder_mod

    _embedder_mod.reset()
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


@pytest.mark.asyncio
async def test_history_returns_all_versions_newest_first(
    control_plane_url,
    mint_test_token,
    pause_loom_memory_merges,
) -> None:
    # Merges paused: loom.memory is RMT(version) keyed without version, so a
    # background merge can collapse the version rows this test asserts on. Once
    # collapsed they're gone — polling can't recover them — so hold them in place.
    from loom import Agent

    ns = f"history-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set("k", {"v": 1}, memory_type="semantic")
        await a.memory.set("k", {"v": 2}, memory_type="semantic")
        await a.memory.set("k", {"v": 3}, memory_type="semantic")

        async def _all_three():
            r = await a.memory.history("k")
            return r if len(r) >= 3 else None

        rows = await eventually(_all_three, description="all 3 versions visible")
        assert len(rows) == 3, rows
        # Newest-first ordering
        versions = [int(r["version"]) for r in rows]
        assert versions == sorted(versions, reverse=True)
        # Values match insertion (newest first)
        values = [r["value"] for r in rows]
        assert values == [{"v": 3}, {"v": 2}, {"v": 1}]
        # Each row has a content_sha256
        assert all(r["content_sha256"] for r in rows)


@pytest.mark.asyncio
async def test_redact_refuses_live_head(
    control_plane_url,
    mint_test_token,
) -> None:
    """memory.redact MUST NOT scrub the row that memory.get returns —
    that would silently destroy live data. Caller must memory.delete
    first; the post-delete head (tombstoned) is then redactable."""
    from loom import Agent

    ns = f"redact-head-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        s = await a.memory.set("k", {"secret": "should not survive"}, memory_type="semantic")
        head_id = s["memory_id"]
        # Ensure the row is visible before redact reasons about which row is head.
        await eventually(lambda: a.memory.get("k"), description="row visible")
        result = await a.memory.redact(head_id, s["version"], reason="head test", redacted_by="t")
        assert result["redacted"] is False
        assert result["refused_head"] is True
        # Value should still be readable — redact didn't fire
        got = await a.memory.get("k")
        assert got is not None
        assert got["value"] == {"secret": "should not survive"}


@pytest.mark.xfail(
    strict=False,
    reason=(
        "redact-of-a-historical-row is best-effort: loom.memory is "
        "ReplacingMergeTree(version) keyed by identity+memory_key (version not "
        "in the sort key), so a background merge can collapse the non-head "
        "version away before the scrub, and pausing merges would block the "
        "redact mutation itself. Cannot be made deterministic without a schema "
        "change. See MemoryRedactInput. xpasses when no merge intervenes."
    ),
)
@pytest.mark.asyncio
async def test_redact_scrubs_historical_row(
    control_plane_url,
    mint_test_token,
) -> None:
    """Write three versions, redact the oldest; live head + history intact,
    redacted row shows '[REDACTED]' + redacted_at. Best-effort under RMT —
    see the xfail marker + MemoryRedactInput."""
    from loom import Agent

    ns = f"redact-historical-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        r1 = await a.memory.set("k", {"v": 1, "secret": "leak"}, memory_type="semantic")
        await a.memory.set("k", {"v": 2}, memory_type="semantic")
        r3 = await a.memory.set("k", {"v": 3}, memory_type="semantic")

        # All three versions must be visible before redacting a historical row —
        # redact is an ALTER UPDATE WHERE memory_id=… AND version=…; if r1 hasn't
        # flushed it matches nothing.
        async def _three():
            r = await a.memory.history("k")
            return r if len(r) >= 3 else None

        await eventually(_three, description="3 versions visible before redact")

        # Redact the FIRST (oldest) row. All versions share one memory_id, so the
        # version pins the specific historical row.
        result = await a.memory.redact(
            r1["memory_id"], r1["version"], reason="secret leak", redacted_by="t"
        )
        assert result["redacted"] is True
        assert result["refused_head"] is False
        assert result["redacted_at"]

        # Live head untouched
        head = await a.memory.get("k")
        assert head is not None
        assert head["value"] == {"v": 3}

        # History shows the redacted row with scrubbed value + marker. The redact
        # is a mutation, so poll until its effect is visible (FINAL view lag).
        async def _redaction_visible():
            rows = await a.memory.history("k")
            by_v = {r["version"]: r for r in rows}
            rr = by_v.get(r1["version"])
            return rows if (rr and rr["value"] == "[REDACTED]") else None

        rows = await eventually(_redaction_visible, description="redaction visible in history")
        assert len(rows) == 3
        # History rows share one memory_id, so key by version to tell them apart.
        by_v = {r["version"]: r for r in rows}
        redacted_row = by_v[r1["version"]]
        assert redacted_row["value"] == "[REDACTED]"
        assert redacted_row["redacted_at"] is not None
        assert "secret leak" in redacted_row["redaction_reason"]
        # The other two rows are unaffected
        assert by_v[r3["version"]]["value"] == {"v": 3}
        assert by_v[r3["version"]]["redacted_at"] is None


@pytest.mark.asyncio
async def test_a_restore_after_delete_and_redact_brings_back_no_redacted_text(
    control_plane_url,
    mint_test_token,
) -> None:
    """Touch, delete, then redact the value: the touch and the delete's tombstone carry
    it, so the redaction scrubs them too, and a restore answers that there is nothing to
    bring back."""
    from loom import Agent

    ns = f"redact-deleted-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        written = await a.memory.set("k", {"secret": "leak"}, memory_type="semantic")
        # A copy writer before the delete (a touch, as an entity pass or a lock would)
        # carries the text forward too.
        await a.memory.touch("k", ttl_seconds=86400)
        assert await a.memory.delete("k") is True

        async def _deleted():
            rows = await a.memory.history("k")
            return rows if len(rows) >= 2 else None

        await eventually(_deleted, description="the tombstone visible before redact")
        result = await a.memory.redact(written["memory_id"], written["version"], reason="pii")
        assert result["redacted"] is True

        async def _scrubbed():
            rows = await a.memory.history("k")
            return rows if all(r["value"] == "[REDACTED]" for r in rows) else None

        await eventually(_scrubbed, description="the version and its tombstone scrubbed")
        restored = await a.memory.restore("k")
        assert restored["restored"] is False and restored["redacted"] is True
        assert await a.memory.get("k") is None


async def _stamp(ns: str, memory_id: str, version: int) -> tuple[str, str] | None:
    """The value and the `redaction_reason` the history holds for a version; None while it
    holds no row of it."""
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT value, redaction_reason FROM loom.memory_versions "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_id = {mid:UUID} AND version = {v:UInt64} LIMIT 1",
        params={"org": ORG, "ns": ns, "mid": memory_id, "v": version},
    )
    return None if row is None else (str(row["value"]), str(row["redaction_reason"]))


async def _stamped_at(ns: str, memory_id: str, version: int) -> datetime | None:
    """The `redacted_at` the history stores for a version, in UTC; None while no stamp
    names the version."""
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT toUnixTimestamp(max(redacted_at)) AS at FROM loom.memory_versions "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_id = {mid:UUID} AND version = {v:UInt64}",
        params={"org": ORG, "ns": ns, "mid": memory_id, "v": version},
    )
    at = (row or {}).get("at")
    return None if at is None else datetime.fromtimestamp(int(at), UTC).replace(tzinfo=None)


def _to_the_second(at: str) -> datetime:
    """A time the wire serves, in UTC, as the store stamps a redaction: to the second."""
    return datetime.fromisoformat(at.replace("Z", "+00:00")).replace(tzinfo=None, microsecond=0)


@pytest.mark.asyncio
async def test_a_redact_of_a_version_an_expiry_anonymized_keeps_the_expirys_reason(
    control_plane_url,
    mint_test_token,
) -> None:
    """An expiry anonymizes a key, and the key is written again. A redaction of the
    anonymized version scrubs it, and the history's row keeps the reason the expiry
    stamped, whole: `expired:anonymize` and the expiry reason its write gave.
    `memory.history` then lists the version below it without its text, under the history
    reason, and with the time the history stores for it or, while it stores none, the
    redaction's."""
    from loom import Agent

    ns = f"redact-expired-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        written = await a.memory.set(
            "k",
            "a private note",
            memory_type="semantic",
            ttl_seconds=1,
            on_expire="anonymize",
            expire_reason="retention",
        )

        async def _anonymized() -> dict[str, Any] | None:
            # The sweep takes the key once its expiry has passed and its scan sees the row.
            await a.call("memory.sweep_expired")
            rows = await a.memory.history("k")
            stamped = (r for r in rows if r["redaction_reason"] == "expired:anonymize|retention")
            return next(stamped, None)

        shell = await eventually(
            _anonymized, max_wait=30.0, interval=1.0, description="the expiry anonymized the key"
        )
        await a.memory.set("k", "the note, written again", memory_type="semantic")

        async def _rewritten() -> dict[str, Any] | None:
            # The redact refuses the key's live head, which is the anonymized version
            # until the read serves the new one.
            got = await a.memory.get("k")
            return got if got and got["value"] == "the note, written again" else None

        await eventually(_rewritten, description="the rewritten head visible before redact")
        result = await a.memory.redact(
            written["memory_id"], shell["version"], reason="pii", redacted_by="t"
        )
        assert result["redacted"] is True

        async def _scrubbed() -> tuple[str, str] | None:
            held = await _stamp(ns, written["memory_id"], int(shell["version"]))
            return held if held and held[0] == '"[REDACTED]"' else None

        _, reason = await eventually(_scrubbed, description="the scrub visible in the history")
        assert reason == "expired:anonymize|retention"

        first = int(written["version"])

        async def _listed() -> tuple[dict[int, dict[str, Any]], datetime | None] | None:
            # The history scrub stamps the version below at a time of its own: a listing
            # counts when the history stores the same stamp before and after it.
            stored = await _stamped_at(ns, written["memory_id"], first)
            listed = {int(r["version"]): r for r in await a.memory.history("k")}
            if first not in listed or await _stamped_at(ns, written["memory_id"], first) != stored:
                return None
            return listed, stored

        listed, own = await eventually(_listed, description="the history lists the version below")
        below, scrubbed = listed[first], listed[int(shell["version"])]
        assert (below["value"], below["redaction_reason"]) == (None, "expired:history")
        assert (scrubbed["value"], scrubbed["redaction_reason"]) == (
            None,
            "expired:anonymize|retention",
        )
        # The version below answers its own time once the history scrub has redacted it,
        # and until then the time of the key's newest version under the marker, which the
        # redaction stamped with its own, to the second.
        marker = _to_the_second(scrubbed["redacted_at"])
        assert _to_the_second(below["redacted_at"]) == (own or marker)
        assert _to_the_second(scrubbed["redacted_at"]) == _to_the_second(result["redacted_at"])


async def _shared_value(ns: str, key: str) -> str:
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT value FROM loom.shared FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        params={"org": ORG, "ns": ns, "k": key},
    )
    assert row is not None, key
    return str(row["value"])


async def _promote_then_redact(
    control_plane_url: str, mint_test_token: Any, *, reverted: bool
) -> tuple[str, set[str]]:
    """Promote a secret, overwrite it (and write it again when `reverted`), redact the
    first version; the copy's value and the keys a shared search then finds."""
    from loom import Agent

    ns = f"redact-shared-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        versions_written = 3 if reverted else 2

        async def shared_keys() -> set[str]:
            hits = await a.memory.search("vault code", scope="shared", top_k=5)
            return {h.memory_key for h in hits}

        async def copy_found() -> bool:
            return "k" in await shared_keys()

        async def all_versions() -> list[Any] | None:
            r = await a.memory.history("k")
            return r if len(r) >= versions_written else None

        first = await a.memory.set("k", _SECRET, memory_type="semantic")
        await a.memory.promote("k")

        await a.memory.set("k", {"note": "the code was rotated"}, memory_type="semantic")
        # The edit alone leaves the copy served.
        await eventually(copy_found, description="the shared copy is found")
        if reverted:
            await a.memory.set("k", _SECRET, memory_type="semantic")

        # The redact finds its version in history: wait until every write is there.
        await eventually(all_versions, description="the versions visible before redact")
        result = await a.memory.redact(
            first["memory_id"], first["version"], reason="leak", redacted_by="t"
        )
        assert result["redacted"] is True
        return await _shared_value(ns, "k"), await shared_keys()


@pytest.mark.asyncio
async def test_a_redact_scrubs_the_shared_copy_of_its_text(
    control_plane_url, mint_test_token
) -> None:
    """A version promoted to the shared layer and then redacted leaves it: the copy's text
    is scrubbed and a shared search no longer finds it."""
    from server.memory.domain.redaction_lineage import REDACTED_VALUE

    value, keys = await _promote_then_redact(control_plane_url, mint_test_token, reverted=False)
    assert value == REDACTED_VALUE
    assert "k" not in keys


@pytest.mark.asyncio
async def test_the_shared_copy_stays_while_the_live_head_holds_the_text(
    control_plane_url, mint_test_token
) -> None:
    """An edit reverted byte for byte holds the text again: the copy stays, as the head
    does."""
    value, keys = await _promote_then_redact(control_plane_url, mint_test_token, reverted=True)
    assert json.loads(value) == _SECRET
    assert "k" in keys


async def _spent(ns: str) -> tuple[int, float, list[str]] | None:
    """The aggregate over the namespace's `spent` operands: count, sum and objects."""
    from server.core.ch import get_client
    from server.memory.app.retrieval import fetch_derived_aggregate

    got = await fetch_derived_aggregate(
        get_client(),
        org=ORG,
        namespace=ns,
        subject="user",
        predicate="spent",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    if got is None:
        return None
    return int(got["count"]), float(got["sum"]), [i["object"] for i in got["items"]]


@pytest.mark.asyncio
async def test_a_redact_deletes_the_operands_its_version_stated(
    control_plane_url, mint_test_token
) -> None:
    """Two versions of a key each state one operand. A redact of the first deletes that
    version's operand, and the aggregate serves the second's alone. Fails when the
    aggregate still counts the first version's operand."""
    from loom import Agent

    from server.core.ch import get_client

    ns = f"redact-facts-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])

    def purchase(text: str, amount: float, on: str) -> dict[str, Any]:
        operand = {"predicate": "spent", "object": on, "category": "gear", "numeric_value": amount}
        return {"memory_key": "purchase", "value": text, "derived": [operand]}

    async def stored() -> int:
        row = await get_client().query_one(
            "SELECT count() AS n FROM loom.derived_facts "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": ORG, "ns": ns},
        )
        return int(row["n"])

    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        helmet = purchase("I spent 40 on a helmet.", 40, "helmet")
        pump = purchase("The pump cost 25.", 25, "pump")
        [first] = (await a.memory.bulk_set([helmet]))["written"]
        [second] = (await a.memory.bulk_set([pump]))["written"]
        assert 0 < first["version"] < second["version"]

        # The operand rows are inserted without waiting for their flush, and the redact
        # reads the version it scrubs from the key's history.
        async def _both() -> bool:
            if await stored() != 2 or len(await a.memory.history("purchase")) < 2:
                return False
            return await _spent(ns) == (2, 65.0, ["helmet", "pump"])

        await eventually(_both, description="both versions stored and their operands counted")

        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True and result["refused_head"] is False

        assert await stored() == 1
        assert await _spent(ns) == (1, 25.0, ["pump"])
        head = await a.memory.get("purchase")
        assert head is not None and head["value"] == "The pump cost 25."


@pytest.mark.asyncio
async def test_a_redact_keeps_the_operands_of_text_the_live_head_still_holds(
    control_plane_url, mint_test_token
) -> None:
    """A pin copies a version's text to a new head and writes no operand. A redact of the
    version below it scrubs that version and keeps the operand, which is the head's.
    Fails when the purge runs whatever the head holds: the aggregate loses the operand of
    a text the key still serves."""
    from loom import Agent

    ns = f"redact-facts-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    text = "I spent 40 on a helmet."
    operand = {"predicate": "spent", "object": "helmet", "category": "gear", "numeric_value": 40}

    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        entry = {"memory_key": "purchase", "value": text, "derived": [operand]}
        [first] = (await a.memory.bulk_set([entry]))["written"]
        await a.memory.pin("purchase", text)

        async def _copied() -> bool:
            if len(await a.memory.history("purchase")) < 2:
                return False
            return await _spent(ns) == (1, 40.0, ["helmet"])

        await eventually(_copied, description="the pinned copy stored and the operand counted")

        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True and result["refused_head"] is False

        assert await _spent(ns) == (1, 40.0, ["helmet"])
        head = await a.memory.get("purchase")
        assert head is not None and head["value"] == text


@pytest.mark.asyncio
async def test_a_redact_of_the_last_copy_of_a_text_deletes_the_operands_stated_beside_it(
    control_plane_url, mint_test_token
) -> None:
    """A version states an operand and a touch copies its text to a new head, which
    states none. A redact of the first version keeps the operand, which is the head's.
    The key then takes other text with an operand of its own, and a redact of the touched
    version scrubs the last copy of the first text: the aggregate serves the second
    operand alone. Fails when a redact deletes the operands of the versions it scrubs:
    the touched version stated none, so the first version's operand stays counted with
    its text gone from every version."""
    from loom import Agent

    ns = f"redact-facts-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])

    def purchase(text: str, amount: float, on: str) -> dict[str, Any]:
        operand = {"predicate": "spent", "object": on, "category": "gear", "numeric_value": amount}
        return {"memory_key": "purchase", "value": text, "derived": [operand]}

    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        helmet = purchase("I spent 40 on a helmet.", 40, "helmet")
        [first] = (await a.memory.bulk_set([helmet]))["written"]
        await a.memory.touch("purchase", ttl_seconds=86400)

        async def _copied() -> int | None:
            versions = [int(r["version"]) for r in await a.memory.history("purchase")]
            if len(versions) < 2 or await _spent(ns) != (1, 40.0, ["helmet"]):
                return None
            return max(versions)

        copy = await eventually(
            _copied, description="the touched copy stored and the operand counted"
        )
        assert copy > first["version"]

        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True and result["refused_head"] is False
        assert await _spent(ns) == (1, 40.0, ["helmet"])

        [second] = (await a.memory.bulk_set([purchase("The pump cost 25.", 25, "pump")]))["written"]
        assert second["version"] > copy

        async def _both() -> bool:
            if len(await a.memory.history("purchase")) < 3:
                return False
            return await _spent(ns) == (2, 65.0, ["helmet", "pump"])

        await eventually(_both, description="the next text stored and both operands counted")

        result = await a.memory.redact(first["memory_id"], copy, reason="pii")
        assert result["redacted"] is True and result["refused_head"] is False

        assert await _spent(ns) == (1, 25.0, ["pump"])
        head = await a.memory.get("purchase")
        assert head is not None and head["value"] == "The pump cost 25."


async def _suggestions_left(org: str, ns: str, ids: list[str]) -> int:
    """The stored versions of the suggestions `ids` that still hold a reason or a quote,
    each version counted: no FINAL."""
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.memory_suggestions "
        "WHERE org = {org:String} AND namespace = {ns:String} AND id IN {ids:Array(String)} "
        "AND (reason != '' OR quote != '')",
        params={"org": org, "ns": ns, "ids": ids},
    )
    return int((row or {}).get("n") or 0)


async def _newest(org: str, ns: str, row: dict[str, Any]) -> dict[str, Any]:
    from server.memory.store import link_suggestions as store

    (got,) = [
        r
        for r in await store.by_ids(org, ns, [row["id"]])
        if r["fingerprint"].decode() == row["fingerprint"]
    ]
    return got


async def _two_versions_and_a_target(a: Any, ns: str) -> tuple[Any, Any, Any, Any]:
    """`k` written twice and `t` once: the first version's answer, `k`'s first and second
    versions as read, and `t` as read."""
    from tests.integration._suggestions import read_back

    first = await a.memory.set("k", _SECRET, memory_type="semantic")
    old = (await read_back(ORG, ns, ["k"]))["k"]
    await a.memory.set("k", {"note": "the code was rotated"}, memory_type="semantic")
    await a.memory.set("t", {"note": "the vault opens at nine"}, memory_type="semantic")

    async def written() -> Any:
        rows = await read_back(ORG, ns, ["k", "t"])
        both = len(rows) == 2 and rows["k"].content_sha256 != old.content_sha256
        return rows if both and len(await a.memory.history("k")) >= 2 else None

    rows = await eventually(written, description="both keys written")
    return first, old, rows["k"], rows["t"]


@pytest.mark.asyncio
async def test_redact_scrubs_pending_suggestions(control_plane_url, mint_test_token) -> None:
    """A redaction drops the pending suggestions bound to the redacted text at either end,
    with their reason and quote blanked, and leaves the ones bound to the current text."""
    from loom import Agent

    from server.core.datetimes import naive_utc_now_ms
    from server.memory.store import link_suggestions as store
    from tests.integration._suggestions import pending

    ns = f"redact-suggest-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        first, old, new, other = await _two_versions_and_a_target(a, ns)
        at = naive_utc_now_ms()
        quoting = [
            pending(old, other, at=at) | {"quote": "the vault code is 4417"},
            pending(other, old, at=at, relation="derived_from"),
            pending(old, at=at, kind="requirement"),
        ]
        # Another pair than the first's: a suggestion is one per pair.
        current = pending(new, other, at=at, relation="derived_from")
        await store.put_suggestions([*quoting, current])
        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True
    for s in quoting:
        got = await _newest(ORG, ns, s)
        assert (got["state"], got["decision_code"]) == ("dropped", "redacted"), s["id"]
    assert await _suggestions_left(ORG, ns, [s["id"] for s in quoting]) == 0
    kept = await _newest(ORG, ns, current)
    assert kept["state"] == "pending" and kept["reason"] == current["reason"]


@pytest.mark.asyncio
async def test_redact_leaves_another_users_suggestions_on_the_same_text(
    control_plane_url, mint_test_token
) -> None:
    """Another user's row at the key holds the redacted text too, and so its hash, which
    covers the text alone: the redaction drops the suggestions bound to the redacted row
    and leaves those bound to the other user's row, which still serves the text."""
    from loom import Agent

    from server.core.datetimes import naive_utc_now_ms
    from server.memory.store import link_suggestions as store
    from tests.integration._suggestions import pending

    ns = f"redact-suggest-users-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        first, old, _, other = await _two_versions_and_a_target(a, ns)
        wrote = await a.memory.set("k", _SECRET, memory_type="semantic", user_id="u-b")
        assert wrote["memory_id"] != old.memory_id
        assert wrote["content_sha256"] == old.content_sha256
        theirs = old.model_copy(update={"memory_id": wrote["memory_id"], "user_id": "u-b"})
        at = naive_utc_now_ms()
        # A kind's fingerprint is its key and kind, and a link's its keys and relation, so
        # each pair differs from the other row's.
        mine = [pending(old, other, at=at), pending(old, at=at, kind="requirement")]
        kept = [
            pending(other, theirs, at=at, relation="derived_from"),
            pending(theirs, at=at, kind="decision"),
        ]
        await store.put_suggestions([*mine, *kept])
        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True
    for s in mine:
        got = await _newest(ORG, ns, s)
        assert (got["state"], got["decision_code"]) == ("dropped", "redacted"), s["id"]
    for s in kept:
        got = await _newest(ORG, ns, s)
        assert (got["state"], got["reason"], got["quote"]) == (
            "pending",
            s["reason"],
            s["quote"],
        ), s["id"]
    assert await _suggestions_left(ORG, ns, [s["id"] for s in kept]) == 2


@pytest.mark.asyncio
async def test_redact_keeps_suggestions_while_the_head_holds_the_text(
    control_plane_url, mint_test_token
) -> None:
    """A touch copies the text into the live head; redacting the version it copied leaves
    that text served, so a suggestion bound to its hash stays pending with its reason."""
    from loom import Agent

    from server.core.datetimes import naive_utc_now_ms
    from server.memory.store import link_suggestions as store
    from tests.integration._suggestions import pending, read_back

    ns = f"redact-suggest-head-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        first = await a.memory.set("k", _SECRET, memory_type="semantic")
        old = (await read_back(ORG, ns, ["k"]))["k"]
        await a.memory.touch("k", ttl_seconds=86400)

        async def touched() -> Any:
            head = (await read_back(ORG, ns, ["k"]))["k"]
            return head if head.version != old.version else None

        head = await eventually(touched, description="the touch is the live head")
        assert head.content_sha256 == old.content_sha256
        s = pending(head, at=naive_utc_now_ms(), kind="requirement")
        await store.put_suggestions([s])
        result = await a.memory.redact(first["memory_id"], first["version"], reason="pii")
        assert result["redacted"] is True
    kept = await _newest(ORG, ns, s)
    assert (kept["state"], kept["reason"]) == ("pending", s["reason"])


@pytest.mark.asyncio
async def test_scrub_failure_fails_the_redaction(
    control_plane_url, mint_test_token, monkeypatch
) -> None:
    """A redaction whose suggestion purge fails raises: the text it should have removed
    may still be stored, so the redaction is not done."""
    from loom import Agent

    import server.memory.store as memory_repo
    from server.memory.app.curation import redact_version
    from server.memory.store import link_suggestions as store

    ns = f"redact-suggest-fail-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        first, *_ = await _two_versions_and_a_target(a, ns)

    async def unreachable(*_a: Any, **_k: Any) -> int:
        raise ConnectionError("ClickHouse is unreachable")

    monkeypatch.setattr(store, "purge_redacted_text", unreachable)
    target = await memory_repo.find_history_target(ORG, first["memory_id"], first["version"])
    assert target is not None
    with pytest.raises(ConnectionError):
        await redact_version(
            ORG,
            target,
            first["version"],
            memory_id=first["memory_id"],
            reason="pii",
            redacted_by="t",
            gated=False,
        )


@pytest.mark.asyncio
async def test_redact_deletes_every_version_holding_text() -> None:
    """The suggestion scrub a redaction runs removes every stored version that holds the
    text: a pending suggestion's earlier version a refresh replaced, an accepted
    suggestion's pending version, and the versions of a suggestion first seen in an older
    partition. FINAL then serves each one's blank newest version."""
    from datetime import timedelta

    from server.core.datetimes import naive_utc_now_ms
    from server.memory.app import link_suggestions
    from server.memory.store import link_suggestions as store
    from server.memory.store.rows import MemoryRow
    from tests.integration._suggestions import pending

    ns = f"redact-suggest-versions-{uuid.uuid4().hex[:6]}"
    now = naive_utc_now_ms()

    def row(key: str, sha: str) -> MemoryRow:
        return MemoryRow(
            memory_id=str(uuid.uuid4()),
            org=ORG,
            namespace=ns,
            agent="t",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value="text",
            confidence=1.0,
            version=1,
            pinned=False,
            created_at=now,
            expires_at=None,
            content_sha256=sha,
        )

    redacted, target = row("k", "a" * 64), row("t", "b" * 64)
    refreshed = pending(redacted, target, at=now - timedelta(minutes=2))
    accepted = pending(target, redacted, at=now - timedelta(minutes=2), relation="derived_from")
    older = pending(redacted, at=now - timedelta(minutes=2), kind="requirement") | {
        # An older month's partition, which a merge never joins with this month's.
        "first_seen_at": now - timedelta(days=40),
    }
    await store.put_suggestions([refreshed, accepted, older])
    await store.put_suggestions(
        [
            store.suggestion_version(refreshed, state="pending", now=now, reason="reworded"),
            store.suggestion_version(accepted, state="accepted", now=now),
            store.suggestion_version(older, state="pending", now=now, reason="again"),
        ]
    )
    ids = [refreshed["id"], accepted["id"], older["id"]]
    assert await _suggestions_left(ORG, ns, ids) == 5
    dropped = await link_suggestions.scrub_redacted(ORG, ns, "k", redacted.memory_id, "a" * 64)
    assert dropped == 2
    assert await _suggestions_left(ORG, ns, ids) == 0
    states = {s["id"]: (await _newest(ORG, ns, s))["state"] for s in (refreshed, accepted, older)}
    assert states == {
        refreshed["id"]: "dropped",
        accepted["id"]: "accepted",
        older["id"]: "dropped",
    }


@pytest.mark.asyncio
async def test_redact_retry_purges_without_a_pending_row() -> None:
    """A retried redaction finds no pending suggestion, since the first run dropped them,
    and still deletes an older version that holds the text."""
    from datetime import timedelta

    from server.core.datetimes import naive_utc_now_ms
    from server.memory.app import link_suggestions
    from server.memory.store import link_suggestions as store
    from server.memory.store.rows import MemoryRow
    from tests.integration._suggestions import pending

    ns = f"redact-suggest-retry-{uuid.uuid4().hex[:6]}"
    now = naive_utc_now_ms()
    redacted = MemoryRow(
        memory_id=str(uuid.uuid4()),
        org=ORG,
        namespace=ns,
        agent="t",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="text",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=now,
        expires_at=None,
        content_sha256="c" * 64,
    )
    s = pending(redacted, at=now - timedelta(minutes=1), kind="requirement")
    await store.put_suggestions([s])
    await store.put_suggestions(
        [store.suggestion_version(s, state="dropped", now=now, decision_code="redacted")]
    )
    assert await _suggestions_left(ORG, ns, [s["id"]]) == 1
    assert await link_suggestions.scrub_redacted(ORG, ns, "k", redacted.memory_id, "c" * 64) == 0
    assert await _suggestions_left(ORG, ns, [s["id"]]) == 0


@pytest.mark.asyncio
async def test_the_history_scrub_redacts_the_versions_below_an_anonymized_one_in_the_store(
    control_plane_url,
    mint_test_token,
) -> None:
    """A key written three times, the last under an `anonymize` timer, and a key written
    twice under none. Once the expiry has anonymized the first key, the passes of the
    history scrub redact each version below the one the expiry wrote, in the history the
    store keeps, with the history reason, and leave both versions of the other key as
    written."""
    from loom import Agent

    from server.core import pg
    from server.memory.workers import anonymized_history as worker

    if pg.authority() == "postgres":
        pytest.skip("the history scrub runs under the ClickHouse authority")
    ns = f"history-scrub-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        drafts = [
            await a.memory.set("k", f"a private note, draft {i}", memory_type="semantic")
            for i in range(2)
        ]
        await a.memory.set(
            "k",
            "a private note, final",
            memory_type="semantic",
            ttl_seconds=1,
            on_expire="anonymize",
        )
        kept = [
            await a.memory.set("other", f"a note that stays, draft {i}", memory_type="semantic")
            for i in range(2)
        ]

        async def _anonymized() -> dict[str, Any] | None:
            # The sweep takes the key once its expiry has passed and its scan sees the row.
            await a.call("memory.sweep_expired")
            rows = await a.memory.history("k")
            return next((r for r in rows if r["redaction_reason"] == "expired:anonymize"), None)

        await eventually(
            _anonymized, max_wait=30.0, interval=1.0, description="the expiry anonymized the key"
        )

        # A lap from the epoch, whatever lap an earlier run left on the status row; the
        # passes after it go on from where it stands, and rest after each stamp.
        await worker._pass(None)

        async def _scrubbed() -> list[tuple[str, str]] | None:
            await worker.run_pass()
            stamps = [await _stamp(ns, d["memory_id"], int(d["version"])) for d in drafts]
            done = all(s is not None and s[1] == "expired:history" for s in stamps)
            return [s for s in stamps if s is not None] if done else None

        stamps = await eventually(
            _scrubbed, max_wait=120.0, interval=1.0, description="the scrub stamped the drafts"
        )
        assert not any("draft" in value for value, _ in stamps), stamps
        for i, row in enumerate(kept):
            value, reason = await _stamp(ns, row["memory_id"], int(row["version"])) or ("", "-")
            assert (json.loads(value), reason) == (f"a note that stays, draft {i}", ""), (i, reason)
