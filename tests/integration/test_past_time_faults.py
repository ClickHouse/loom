"""Reads for another time under faults: every answer is correct, declared incomplete
(a coverage block that is not complete and names why), or refused with the 503.

The handlers run in this process. Their ClickHouse client reaches the server only
through a TCP proxy that injects the fault; a second client goes straight to the
server for the rows a case inserts or counts itself.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._fault_proxy import FaultProxy
from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios._harness import (
    Place,
    Store,
    covered,
    gap_reasons,
    insert_version,
    register_aged,
    said,
    stamp_time,
)

pytestmark = [
    pytest.mark.recovery,
    pytest.mark.slow,
    pytest.mark.usefixtures("ch_target_required"),
]

AGENT = "faults"
# The head of the statement the client sends for an insert into the memory table, and
# a fragment of the statement that reads the erasure fence.
MEMORY_INSERT = b"INSERT INTO loom.memory ("
FENCE_READ = b"FROM loom.erasure_requests"
READERS = 20
_HOURS = timedelta(hours=1)


@dataclass
class Rig:
    """One org behind the proxy: the handlers of this process, and a direct client."""

    proxy: FaultProxy
    direct: Any
    org: str
    base_url: str

    def scope(self, namespace: str, **more: Any) -> dict[str, Any]:
        return {"org": self.org, "namespace": namespace, "agent": AGENT, **more}

    async def set(self, namespace: str, key: str, value: str, **more: Any) -> dict[str, Any]:
        from server.memory.api.models_crud import MemorySetInput
        from server.memory.app.write import handle_memory_set

        out = await handle_memory_set(
            MemorySetInput(**self.scope(namespace, **more), memory_key=key, value=value)
        )
        return out.model_dump(mode="json")

    async def get(self, namespace: str, key: str, at: datetime, **more: Any) -> dict[str, Any]:
        from server.memory.api.models_crud import MemoryGetInput
        from server.memory.app.handlers import handle_memory_get

        out = await handle_memory_get(
            MemoryGetInput(**self.scope(namespace, **more), memory_key=key, known_as_of=at)
        )
        return out.model_dump(mode="json")

    async def list(self, namespace: str, at: datetime, **more: Any) -> dict[str, Any]:
        from server.memory.api.models_crud import MemoryListInput
        from server.memory.app.query import handle_memory_list

        out = await handle_memory_list(
            MemoryListInput(**self.scope(namespace, **more), known_as_of=at)
        )
        return out.model_dump(mode="json")

    async def search(self, namespace: str, query: str, at: datetime) -> dict[str, Any]:
        from server.memory.api.models_search import MemorySearchInput
        from server.memory.app.search.handler import handle_memory_search

        out = await handle_memory_search(
            MemorySearchInput(**self.scope(namespace), query=query, known_as_of=at)
        )
        return out.model_dump(mode="json")

    async def history(self, namespace: str, key: str) -> list[dict[str, Any]]:
        from server.memory.api.models_temporal import MemoryHistoryInput
        from server.memory.app.curation import handle_memory_history

        out = await handle_memory_history(
            MemoryHistoryInput(**self.scope(namespace), memory_key=key)
        )
        return list(out.model_dump(mode="json")["rows"])

    def count(self, sql: str, **params: Any) -> int:
        rows = self.direct.query(sql, parameters={"org": self.org, **params}).result_rows
        return int(rows[0][0])


@pytest.fixture
async def rig(
    ch_client: Any, control_plane_url: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Rig]:
    from server.core.ch import describe_cache_clear, get_client
    from server.memory.app import after_write
    from server.settings import settings

    proxy = FaultProxy(settings.ch_host, int(settings.ch_port))
    await proxy.start()
    monkeypatch.setattr(settings, "ch_host", "127.0.0.1")
    monkeypatch.setattr(settings, "ch_port", proxy.port)
    monkeypatch.setattr(settings, "ch_secure", False)
    describe_cache_clear()
    client = get_client()
    await client.connect()
    try:
        yield Rig(proxy, ch_client, unique_org("past-faults"), control_plane_url)
    finally:
        proxy.mode, proxy.match = "pass", b""
        await after_write.drain(timeout_s=60)
        await client.disconnect()
        await proxy.stop()
        describe_cache_clear()


async def _refused(read: Awaitable[Any]) -> None:
    """The read is refused with the 503 a store that cannot be read answers."""
    from server.core.errors import LoomServerError

    with pytest.raises(LoomServerError) as refusal:
        await read
    assert refusal.value.status_code == 503, refusal.value
    assert refusal.value.code == "BACKEND_UNAVAILABLE", refusal.value


def _settle_s() -> float:
    from server.core.past_time import settle_seconds

    return float(settle_seconds())


def _incomplete(answer: dict[str, Any]) -> None:
    """The answer says it may miss a write that is still landing."""
    block = covered(answer)
    assert block["complete"] is False and block["precision"]["settled"] is False, answer
    assert "pending" in gap_reasons(answer), answer


async def _store_down(rig: Rig) -> None:
    """Every connection is closed: each read is refused, and none answers a partial
    page or a block that says it is complete."""
    text = "the gate code is four four seven one"
    wrote = await rig.set("store-down", "gate", text)
    at = stamp_time(wrote["version"])
    rig.proxy.mode = "cut"
    await _refused(rig.get("store-down", "gate", at))
    await _refused(rig.list("store-down", at))
    await _refused(rig.search("store-down", text, at))
    assert rig.proxy.cuts >= 3
    rig.proxy.mode = "pass"
    back = await rig.get("store-down", "gate", at)
    assert (said(back), back["version"]) == (text, wrote["version"]), back


async def _slow_insert(rig: Rig) -> None:
    """The response to the memory insert is held: a read during it says a write may
    still land, and after the settle window the read of that instant holds the version
    exactly when it was recorded by the instant."""
    text = "the ferry berths at pier nine"
    rig.proxy.match, rig.proxy.hold_s, rig.proxy.mode = MEMORY_INSERT, 5.0, "hold"
    write = asyncio.create_task(rig.set("slow-insert", "berth", text))
    await asyncio.wait_for(rig.proxy.held.wait(), timeout=60)
    instant = datetime.now(UTC)
    assert not write.done()
    _incomplete(await rig.get("slow-insert", "never-written", instant))
    _incomplete(await rig.list("slow-insert", instant))
    wrote = await write
    await asyncio.sleep(_settle_s() + 1)
    after = await rig.get("slow-insert", "berth", instant)
    assert covered(after)["precision"]["settled"] is True, after
    if stamp_time(wrote["version"]) <= instant:
        assert (said(after), after["version"]) == (text, wrote["version"]), after
    else:
        assert said(after) == "no_recorded_assertion", after


async def _uncertain_insert(rig: Rig) -> None:
    """The response to a committed insert is dropped and the write retried: the history
    holds one row for the version, and the reads agree on it."""
    text = "high tide is at six in the morning"
    rig.proxy.match, rig.proxy.mode = MEMORY_INSERT, "drop_response"
    wrote = await rig.set("uncertain", "tide", text)
    assert rig.proxy.drops == 1
    assert (
        rig.count(
            "SELECT count() FROM loom.memory_versions FINAL WHERE org = {org:String}"
            " AND namespace = 'uncertain' AND memory_key = 'tide'"
        )
        == 1
    )
    rows = await rig.history("uncertain", "tide")
    assert [row["version"] for row in rows] == [wrote["version"]], rows
    at = stamp_time(wrote["version"])
    got = await rig.get("uncertain", "tide", at)
    assert (said(got), got["version"]) == (text, wrote["version"]), got
    listed = await rig.list("uncertain", at)
    held = [(e["memory_key"], e["version"]) for e in listed["entries"]]
    assert held == [("tide", wrote["version"])], listed


async def _duplicate(rig: Rig) -> None:
    """One payload sent twice with one idempotency key leaves one version. Sent again
    with another key it leaves two versions with one content hash, and a read between
    the sends returns the first."""
    text = "the quay opens at seven"
    store, place = Store(rig.base_url, rig.org), Place("duplicate", "")

    async def send(key: str) -> dict[str, Any]:
        sent = await store.post(
            "memory.set",
            {**store.key(place, "quay"), "value": text},
            headers={"Idempotency-Key": key},
        )
        assert sent.status_code == 200, sent.text
        return dict(sent.json())

    first = await send("past-faults-one")
    again = await send("past-faults-one")
    assert again["version"] == first["version"], (first, again)
    between = await store.get(place, "quay", None, datetime.now(UTC))
    assert (said(between), between["version"]) == (text, first["version"]), between
    other = await send("past-faults-two")
    assert other["content_sha256"] == first["content_sha256"], (first, other)
    rows = (await store.ok("memory.history", **store.key(place, "quay")))["rows"]
    assert {row["content_sha256"] for row in rows} == {first["content_sha256"]}, rows
    assert [row["version"] for row in rows] == [other["version"], first["version"]], rows
    assert other["version"] > first["version"], (first, other)


async def _crash_in_write(rig: Rig) -> None:
    """A head whose history row is missing, as a write cut off between the two leaves
    it, read at a settled record time: by key the answer is `pending`, and a list and
    a search leave the key out and say so."""
    now = datetime.now(UTC)
    scope, text = rig.scope("crash"), "the crane lifts forty tonnes"
    insert_version(rig.direct, scope, "kept", "the slipway is twelve metres wide", now - _HOURS * 3)
    first = now - _HOURS * 3
    insert_version(rig.direct, scope, "lost", "the crane lifts thirty tonnes", first)
    cut = insert_version(rig.direct, scope, "lost", text, now - _HOURS, created_at=first)
    rig.direct.command(
        "DELETE FROM loom.memory_versions WHERE org = {org:String}"
        " AND namespace = 'crash' AND memory_key = 'lost' AND version = {version:UInt64}",
        parameters={"org": rig.org, "version": cut},
        settings={"lightweight_deletes_sync": 2},
    )
    at = now - _HOURS / 2
    got = await rig.get("crash", "lost", at)
    assert (got["found"], got["verdict"], got["value"]) == (False, "pending", None), got
    assert "pending" in gap_reasons(got) and not covered(got)["complete"], got
    listed = await rig.list("crash", at)
    assert [e["memory_key"] for e in listed["entries"]] == ["kept"], listed
    assert "pending" in gap_reasons(listed) and not covered(listed)["complete"], listed
    found = await rig.search("crash", text, at)
    assert "lost" not in [hit["memory_key"] for hit in found["results"]], found
    assert text not in str(found), found
    assert "pending" in gap_reasons(found) and not covered(found)["complete"], found


async def _replica_behind(rig: Rig) -> None:
    """Every statement of a read for another time that reads memory content asks the
    store for sequential consistency, so a replica behind the write cannot answer it."""
    from server.core.ch import query_tag

    wrote = await rig.set("replica", "mast", "the mast is thirty metres tall")
    at = stamp_time(wrote["version"])
    tag = f"itest.past-faults-{secrets.token_hex(6)}"
    with query_tag(tag):
        await rig.get("replica", "mast", at)
        await rig.list("replica", at)
        await rig.search("replica", "the mast", at)
    rig.direct.command("SYSTEM FLUSH LOGS query_log")
    rows = rig.direct.query(
        "SELECT Settings['select_sequential_consistency'] AS sequential, count()"
        " FROM system.query_log WHERE event_time > now() - INTERVAL 10 MINUTE"
        " AND type = 'QueryFinish' AND query_kind = 'Select'"
        " AND startsWith(log_comment, {tag:String})"
        " AND hasAny(tables, ['loom.memory', 'loom.memory_versions']) GROUP BY sequential",
        parameters={"tag": tag},
    ).result_rows
    counts = dict(rows)
    assert set(counts) == {"1"} and counts["1"] >= 3, counts


async def _failed_pass(rig: Rig) -> None:
    """The retention pass fails on its `ALTER` and no expiry sweep has run, so the rows
    are all still stored: a key past the window answers `not_retained` and names the
    window, and a head past its expiry is judged at a record time after the expiry as
    a read with no time field judges it now."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.workers import retention_reconcile

    now = datetime.now(UTC).replace(microsecond=0)
    register_aged(rig.direct, rig.org, "failed-pass", retention_days=30)
    old = "the anchor chain is ninety metres"
    lapsed = "the pilot boards at the outer buoy"
    scope = rig.scope("failed-pass")
    insert_version(rig.direct, scope, "old", old, now - timedelta(days=60))
    expiry = {"expires_at": now - timedelta(days=1)}
    insert_version(rig.direct, scope, "lapsed", lapsed, now - timedelta(days=2), **expiry)
    rig.proxy.match, rig.proxy.mode = b"ALTER TABLE", "cut"
    result = await retention_reconcile.run_pass()
    rig.proxy.mode, rig.proxy.match = "pass", b""
    assert rig.proxy.cuts >= 1 and result.alters_issued == 0, (rig.proxy.cuts, result)
    stored = rig.count(
        "SELECT count() FROM loom.memory_versions WHERE org = {org:String}"
        " AND namespace = 'failed-pass'"
    )
    assert stored == 2
    out = await rig.get("failed-pass", "old", now - timedelta(days=45))
    assert (out["found"], out["verdict"]) == (False, "not_retained"), out
    assert old not in str(out) and covered(out)["retention_days"] == 30, out
    assert "retention_window" in gap_reasons(out), out
    today = await handle_memory_get(MemoryGetInput(**rig.scope("failed-pass"), memory_key="lapsed"))
    at_k = await rig.get("failed-pass", "lapsed", now - timedelta(hours=1))
    assert today.found is False and at_k["found"] is False, (today, at_k)
    assert lapsed not in str(at_k), at_k


async def _erasure_race(rig: Rig) -> None:
    """Twenty readers loop on one record time while a user's erasure runs. From the
    moment the request's ledger row exists no answer holds the erased text, a read
    whose fence read fails is refused, and after completion the answer is that of a
    key that never existed."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.handlers import handle_erasure_request

    text = "the harbour master's private number is five five five zero one nine nine"
    user = {"user_id": "erased-reader"}
    wrote = await rig.set("erasure", "number", text, **user)
    at = stamp_time(wrote["version"])
    before = await rig.get("erasure", "number", at, **user)
    assert said(before) == text, before
    # A failed fence read refuses the read, whatever the history holds.
    rig.proxy.match, rig.proxy.mode = FENCE_READ, "cut"
    await _refused(rig.get("erasure", "number", at, **user))
    assert rig.proxy.cuts >= 1
    rig.proxy.mode, rig.proxy.match = "pass", b""

    ledger = (
        "SELECT count() FROM loom.erasure_requests WHERE org = {org:String}"
        " AND scope_value = 'erased-reader'"
    )
    done, warm, cold = asyncio.Event(), asyncio.Event(), asyncio.Event()
    # The number of answers after which every reader has sent a read past the ledger row.
    enough = [float("inf")]
    # (when the read was sent, whether its answer held the text)
    answers: list[tuple[float, bool]] = []
    clock = asyncio.get_running_loop().time

    async def reader() -> None:
        while not done.is_set():
            sent = clock()
            out = await rig.get("erasure", "number", at, **user)
            covered(out)
            answers.append((sent, text in str(out)))
            if len(answers) >= READERS:
                warm.set()
            if len(answers) >= enough[0]:
                cold.set()

    def ledger_row() -> float:
        # Polled from a thread: the readers keep the loop busy.
        while not rig.count(ledger):
            time.sleep(0.01)
        return clock()

    readers = [asyncio.create_task(reader()) for _ in range(READERS)]
    seen = asyncio.create_task(asyncio.to_thread(ledger_row))
    await asyncio.wait_for(warm.wait(), timeout=120)
    assert all(held for _, held in answers), "a read before the erasure lacks the text"
    await handle_erasure_request(
        ErasureRequestInput(
            org=rig.org,
            scope_type="user_id",
            scope_value="erased-reader",
            requester="owner@loom.test",
        )
    )
    existed = await asyncio.wait_for(seen, timeout=60)
    # Each reader may have one read in flight that it sent before the row existed.
    enough[0] = len(answers) + 2 * READERS
    await asyncio.wait_for(cold.wait(), timeout=120)
    done.set()
    await asyncio.gather(*readers)
    late = [sent for sent, held in answers if held and sent >= existed]
    assert late == [], f"{len(late)} answers held the erased text after the ledger row"
    assert sum(1 for sent, _ in answers if sent >= existed) >= READERS

    def bare(answer: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in answer.items() if k not in ("memory_key", "request_id")}

    after = await rig.get("erasure", "number", at, **user)
    never = await rig.get("erasure", "never-existed", at, **user)
    assert text not in str(after) and bare(after) == bare(never), (after, never)


CASES: dict[str, Callable[[Rig], Awaitable[None]]] = {
    "store_down": _store_down,
    "slow_insert": _slow_insert,
    "uncertain_insert": _uncertain_insert,
    "duplicate": _duplicate,
    "crash_in_write": _crash_in_write,
    "replica_behind": _replica_behind,
    "failed_pass": _failed_pass,
    "erasure_race": _erasure_race,
}


@pytest.mark.parametrize("fault", list(CASES))
async def test_fault(rig: Rig, fault: str) -> None:
    """Under the fault, every answer for another time is correct, declared incomplete,
    or refused with the 503."""
    await CASES[fault](rig)
