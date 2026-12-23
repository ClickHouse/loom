"""A recheck time flags a fact instead of expiring it, end to end.

A row written with a past `recheck_at` is served with `recheck_due: true` by
`memory.search` and `memory.get`, and its guidance is `recheck_source`; one with a future
time is served without it. A row past its `valid_to` drops from search whatever its
recheck time. `memory.verify` clears a passed one-off time and leaves a version that
names who confirmed; a restatement moves a cadence forward. `namespace.worklist` lists
the due row under `recheck_due`, and `memory.ask` names it.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("recheck")
DUE = "vendor/rate_limit"
AHEAD = "vendor/support_hours"
DUE_TEXT = "The Acme payments API allows 600 requests a minute per key."
AHEAD_TEXT = "Acme payments support answers from 08:00 to 18:00 UTC on weekdays."


def _at(**delta: float) -> str:
    """A time `delta` away from now, as a request sends it."""
    return (datetime.now(UTC) + timedelta(**delta)).replace(microsecond=0).isoformat()


def _when(value: str | None) -> datetime | None:
    """A time a response served: naive UTC, the column's form."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


class _Ns:
    """One namespace's calls, under a person's token."""

    def __init__(self, agent: Any, ns: str) -> None:
        self.agent, self.ns = agent, ns

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        fields = {"org": ORG, "namespace": self.ns, **body}
        if op.startswith("memory.") and op not in ("memory.verify", "memory.update"):
            fields.setdefault("agent", "w")
        return await self.agent.transport.post(f"/v1/{op}", fields)

    async def get(self, key: str) -> dict[str, Any]:
        return await self.call("memory.get", memory_key=key)

    async def hits(self, query: str) -> dict[str, dict[str, Any]]:
        out = await self.call("memory.search", query=query, top_k=10)
        return {h["memory_key"]: h for h in out["results"]}


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any):
    from loom import Agent

    name = f"rc-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(
        org=ORG,
        namespaces=[name],
        roles=["admin", "writer"],
        subject="ana@example.com",
        is_service_account=False,
    )
    async with Agent(
        org=ORG, namespace=name, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        yield _Ns(a, name)


@pytest.mark.asyncio
async def test_a_passed_recheck_time_flags_the_row_and_a_future_one_does_not(ns: _Ns) -> None:
    due = await ns.call("memory.set", memory_key=DUE, value=DUE_TEXT, recheck_at=_at(days=-1))
    await ns.call("memory.set", memory_key=AHEAD, value=AHEAD_TEXT, recheck_at=_at(days=1))

    got = await ns.get(DUE)
    # A row with no cadence leaves the field off.
    assert got["found"] and got["recheck_due"] is True and "recheck_after_seconds" not in got
    assert _when(got["recheck_at"]) < datetime.now(UTC).replace(tzinfo=None)
    ahead = await ns.get(AHEAD)
    assert ahead["recheck_due"] is False and _when(ahead["recheck_at"]) is not None
    by_id = await ns.call("memory.get_by_id", memory_id=due["memory_id"])
    assert by_id["recheck_due"] is True and by_id["recheck_at"] == got["recheck_at"]
    # Whether a row is due is a question about now, not about the time asked.
    now = _at(seconds=1)
    for past in (
        await ns.call("memory.get", memory_key=DUE, known_as_of=now),
        await ns.call("memory.get_by_id", memory_id=due["memory_id"], known_as_of=now),
    ):
        assert past["found"] and past["recheck_due"] is False

    async def both() -> dict[str, dict[str, Any]] | None:
        hits = await ns.hits("Acme payments API requests support hours")
        return hits if {DUE, AHEAD} <= hits.keys() else None

    hits = await eventually(both, description="both rows searchable")
    assert hits[DUE]["recheck_due"] is True
    guidance = hits[DUE]["use_guidance"]
    assert guidance["next_step"] == "recheck_source"
    assert "source_recheck_needed" in guidance["reasons"]
    assert guidance["freshness"]["recheck"] == "due"
    # A row whose time is ahead says nothing of it on the wire but its guidance.
    assert "recheck_due" not in hits[AHEAD]
    assert hits[AHEAD]["use_guidance"]["freshness"]["recheck"] == "not_due"
    assert "source_recheck_needed" not in hits[AHEAD]["use_guidance"]["reasons"]
    # A search at another time says nothing of today's recheck state either.
    past = await ns.call(
        "memory.search",
        query="Acme payments API requests support hours",
        top_k=10,
        known_as_of=_at(seconds=1),
    )
    found = {h["memory_key"]: h for h in past["results"]}
    assert DUE in found and "recheck_due" not in found[DUE]


@pytest.mark.asyncio
async def test_a_row_past_its_valid_to_drops_from_search_whatever_its_recheck_time(
    ns: _Ns,
) -> None:
    await ns.call("memory.set", memory_key=DUE, value=DUE_TEXT, recheck_at=_at(days=-1))
    gone = "vendor/old_rate_limit"
    await ns.call(
        "memory.set",
        memory_key=gone,
        value="The Acme payments API allowed 300 requests a minute per key.",
        recheck_at=_at(days=-1),
        valid_to=_at(seconds=-30),
    )

    async def served() -> dict[str, dict[str, Any]] | None:
        hits = await ns.hits("Acme payments API requests a minute per key")
        return hits if DUE in hits else None

    hits = await eventually(served, description="the live row searchable")
    assert hits[DUE]["recheck_due"] is True
    assert gone not in hits


@pytest.mark.asyncio
async def test_verify_confirms_the_row_and_history_names_who(ns: _Ns) -> None:
    await ns.call("memory.set", memory_key=DUE, value=DUE_TEXT, recheck_at=_at(days=-1))
    assert (await ns.get(DUE))["recheck_due"] is True

    out = await ns.call("memory.verify", agent="w", memory_key=DUE)
    assert out["found"] and out["changed"] and out["verified_by"] == "human:ana@example.com"

    got = await ns.get(DUE)
    assert got["recheck_due"] is False and got["recheck_at"] is None
    assert got["verification"] == "human"
    rows = (await ns.call("memory.history", memory_key=DUE))["rows"]
    newest, first = rows[0], rows[-1]
    assert newest["version"] == out["version"] and newest["verified_by"] == out["verified_by"]
    assert newest["recheck_at"] is None and first["recheck_at"] is not None
    # Confirmed again with nothing left to move: a new attestation, still no recheck time.
    again = await ns.call("memory.verify", agent="w", memory_key=DUE)
    assert again["changed"] is True and again["version"] > out["version"]
    assert (await ns.get(DUE))["recheck_at"] is None


@pytest.mark.asyncio
async def test_a_restatement_moves_a_cadence_forward_and_an_update_clears_it(ns: _Ns) -> None:
    week = 7 * 86_400
    await ns.call(
        "memory.set",
        memory_key=DUE,
        value=DUE_TEXT,
        recheck_after_seconds=week,
        recheck_at=_at(hours=-1),
    )
    before = await ns.get(DUE)
    assert before["recheck_due"] is True and before["recheck_after_seconds"] == week

    await ns.call("memory.set", memory_key=DUE, value=DUE_TEXT)
    after = await ns.get(DUE)
    assert after["recheck_due"] is False and after["recheck_after_seconds"] == week
    moved = _when(after["recheck_at"]) - datetime.now(UTC).replace(tzinfo=None)
    assert timedelta(days=6, hours=23) < moved <= timedelta(days=7)

    # A tags-only update confirms nothing; a clear drops both columns.
    await ns.call("memory.update", memory_key=DUE, tags=["vendor"])
    assert (await ns.get(DUE))["recheck_at"] == after["recheck_at"]
    await ns.call("memory.update", memory_key=DUE, clear_recheck=True)
    cleared = await ns.get(DUE)
    assert cleared["recheck_at"] is None and "recheck_after_seconds" not in cleared
    # By id: a new value with a date sets that date, the value and nothing else.
    first = _at(days=3)
    out = await ns.call(
        "memory.update_by_id",
        memory_id=cleared["memory_id"],
        value=DUE_TEXT + " Bursts up to 1,000 are allowed.",
        recheck_at=first,
    )
    assert out["updated"]
    revised = await ns.get(DUE)
    assert revised["recheck_due"] is False and _when(revised["recheck_at"]) == _when(first)
    assert revised["value"].endswith("1,000 are allowed.") and revised["tags"] == ["vendor"]
    assert revised["memory_id"] == cleared["memory_id"]

    from loom.errors import LoomError

    with pytest.raises(LoomError) as refused:
        await ns.call(
            "memory.set",
            memory_key=DUE,
            value=DUE_TEXT,
            clear_recheck=True,
            recheck_after_seconds=week,
        )
    assert refused.value.status == 422


@pytest.mark.asyncio
async def test_a_batch_restatement_moves_a_cadence_forward(ns: _Ns) -> None:
    """Fails when a memory.bulk_set entry restating a due row's value leaves the row due
    where a memory.set restatement moves it on, or when the entry's own fields replace the
    stored row's: the batch counts it unchanged, and only the time moves."""
    week = 7 * 86_400
    until = _at(days=30)
    await ns.call(
        "memory.set",
        memory_key=AHEAD,
        value=AHEAD_TEXT,
        tags=["vendor"],
        files=["docs/vendor.md"],
        valid_at=_at(days=-30),
        valid_to=until,
        recheck_after_seconds=week,
        recheck_at=_at(hours=-1),
    )
    before = await ns.get(AHEAD)
    assert before["recheck_due"] is True
    entry = {"memory_key": AHEAD, "value": AHEAD_TEXT, "tags": ["restated"], "confidence": 0.5}
    out = await ns.call("memory.bulk_set", entries=[entry])
    assert out["written"][0]["version"] == 0, out  # unchanged for the batch
    after = await ns.get(AHEAD)
    assert after["recheck_due"] is False and after["recheck_after_seconds"] == week
    assert after["version"] > before["version"]
    # Every field read back is the stored row's but the time the confirmation moved.
    moved = {"version", "version_text", "recheck_at", "recheck_due", "use_guidance"}
    assert {k: v for k, v in after.items() if k not in moved} == {
        k: v for k, v in before.items() if k not in moved
    }
    moved = _when(after["recheck_at"]) - datetime.now(UTC).replace(tzinfo=None)
    assert timedelta(days=6, hours=23) < moved <= timedelta(days=7)


@pytest.mark.asyncio
async def test_the_worklist_and_an_ask_name_the_due_row(ns: _Ns) -> None:
    await ns.call("memory.set", memory_key=DUE, value=DUE_TEXT, recheck_at=_at(days=-1))
    await ns.call("memory.set", memory_key=AHEAD, value=AHEAD_TEXT, recheck_at=_at(days=1))

    # A due row no read serves any longer is not asked about: one past its valid_to, one
    # past its expiry.
    await ns.call(
        "memory.set",
        memory_key="vendor/old_rate_limit",
        value="The Acme payments API allowed 300 requests a minute per key.",
        recheck_at=_at(days=-1),
        valid_to=_at(seconds=-30),
    )
    await ns.call(
        "memory.set",
        memory_key="vendor/promo_rate_limit",
        value="During the launch week the Acme payments API allows 900 requests a minute.",
        recheck_at=_at(days=-1),
        ttl_seconds=1,
    )
    await asyncio.sleep(2)

    listed = await ns.call("namespace.worklist", kinds=["recheck_due"])
    kind = next(k for k in listed["kinds"] if k["kind"] == "recheck_due")
    assert kind["total"] == 1 and kind["settle_op"] == "memory.verify"
    assert [i["memory_key"] for i in listed["items"] if i["kind"] == "recheck_due"] == [DUE]

    async def asked() -> dict[str, Any] | None:
        out = await ns.call(
            "memory.ask",
            query="How many requests a minute does the Acme API allow?",
            allow_synthesis=False,
        )
        return out if DUE in out["memory_keys"] else None

    out = await eventually(asked, description="the due row recalled")
    assert out["recheck_due_keys"] == [DUE]


@pytest.mark.asyncio
async def test_a_moved_key_and_the_startup_pack_keep_the_recheck_time(ns: _Ns) -> None:
    week = 7 * 86_400
    await ns.call(
        "memory.pin",
        memory_key=DUE,
        value=DUE_TEXT,
        recheck_after_seconds=week,
        recheck_at=_at(hours=-1),
    )
    before = await ns.get(DUE)
    assert before["recheck_due"] is True

    async def packed() -> str | None:
        # Under the Postgres authority the pack reads ClickHouse, which the pin reaches when
        # its delivery lands.
        pack = await ns.call("context.pack", agent="w", query="")
        return next((x for x in pack["rendered"].splitlines() if DUE in x), None)

    line = await eventually(packed, description="the pinned row packed")
    assert "recheck_due=true" in line

    moved = "vendor/acme_rate_limit"
    await ns.call("memory.move", from_key=DUE, to_key=moved)
    after = await ns.get(moved)
    assert after["recheck_due"] is True
    assert (after["recheck_at"], after["recheck_after_seconds"]) == (
        before["recheck_at"],
        week,
    )


@pytest.mark.asyncio
async def test_a_packed_decision_past_its_recheck_time_says_so(ns: _Ns) -> None:
    key = "decision/acme_batch_endpoint"
    await ns.call(
        "memory.set",
        memory_key=key,
        memory_type="decision",
        value="Send Acme payments calls through the batch endpoint: the API allows 600 a minute.",
        recheck_at=_at(days=-1),
    )

    async def packed() -> str | None:
        out = await ns.call(
            "context.pack", agent="w", query="Acme payments batch endpoint decision"
        )
        lines = [x for x in out["rendered"].splitlines() if key in x]
        return lines[0] if lines else None

    line = await eventually(packed, description="the decision packed")
    assert "recheck_due=true" in line


@pytest.mark.asyncio
async def test_a_memory_set_passage_reads_the_live_heads_of_its_key(
    ns: _Ns, control_plane_url: str
) -> None:
    """What `memory.ask` marks a passage of a key's memory.set chunks by: the live head of
    the key under each writer the read may read, bounded to one writer when asked."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.reads import key_recheck_heads
    from tests.integration._consolidation import process_stores

    key = "incident/race"
    text = "observed event. " * 110 + "The root cause of bug 109741 was a race."
    await ns.call("memory.set", memory_key=key, value=text, recheck_at=_at(days=-1))
    await ns.call("memory.set", memory_key=key, value=text, agent="x")
    other = "The release checklist lists each step to sign off. " * 40
    await ns.call("memory.set", memory_key="incident/other", value=other, agent="x")

    async with process_stores(control_plane_url):
        heads = await key_recheck_heads(ORG, ns.ns, [key, "incident/other"], scope=WHOLE_NAMESPACE)
        of_key = [h for h in heads if h["memory_key"] == key]
        # The head with a recheck time comes first.
        assert [h["recheck_at"] is not None for h in of_key] == [True, False]
        assert [h["memory_key"] for h in heads].count("incident/other") == 1
        (own,) = await key_recheck_heads(ORG, ns.ns, [key], scope=WHOLE_NAMESPACE, agent="w")
        assert own["recheck_at"] is not None and own["status"] == "active"
        await ns.call("memory.delete", memory_key=key)
        assert await key_recheck_heads(ORG, ns.ns, [key], scope=WHOLE_NAMESPACE, agent="w") == []


@pytest.mark.asyncio
async def test_reading_back_a_passage_an_ask_cited_as_due_says_it_is_due(ns: _Ns) -> None:
    """`memory.get` of a passage of a due fact's memory.set chunks that `memory.ask` named
    under `recheck_due_keys` answers `recheck_due` too."""
    key = "incident/race"
    text = "observed event. " * 110 + "The root cause of bug 109741 was a race."
    await ns.call("memory.set", memory_key=key, value=text, recheck_at=_at(days=-1))

    async def cited() -> list[str] | None:
        out = await ns.call(
            "memory.ask", query="The root cause of bug 109741", allow_synthesis=False
        )
        return [k for k in out["recheck_due_keys"] if k.startswith("chunk:")] or None

    for passage in await eventually(cited, description="a due passage cited"):
        read = await ns.get(passage)
        assert read["found"] and read["recheck_due"] is True, passage


@pytest.mark.asyncio
async def test_lapsed_heads_with_earlier_times_leave_the_due_head_in_the_read(
    ns: _Ns, control_plane_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key held by more writers past their `valid_to` than the read keeps of it, each with
    an earlier recheck time, is still due by its one current head."""
    from server.core.datetimes import naive_utc_now
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain import recheck
    from server.memory.store import reads
    from tests.integration._consolidation import process_stores

    key = "incident/lapsed"
    for writer in ("x", "y"):
        await ns.call(
            "memory.set",
            memory_key=key,
            value="The incident bridge is open.",
            agent=writer,
            recheck_at=_at(days=-2),
            valid_to=_at(days=-1),
        )
    await ns.call(
        "memory.set", memory_key=key, value="The incident bridge is open.", recheck_at=_at(hours=-1)
    )
    monkeypatch.setattr(reads, "RECHECK_HEADS_LIMIT", 2)

    async with process_stores(control_plane_url):
        heads = await reads.key_recheck_heads(ORG, ns.ns, [key], scope=WHOLE_NAMESPACE)
    assert len(heads) == 2
    assert recheck.read_fields(heads[0], naive_utc_now())["recheck_due"] is True
