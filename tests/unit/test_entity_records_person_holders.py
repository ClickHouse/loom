"""The person holders read, over clickhouse-local: a person key finds the served records of
the asked (namespace, kind) pairs that hold it, at most `pool` of each key; another
kind's, another namespace's, another org's and a record retired past the window are no
holders; keys whose holders reach a statement's row bound are read again, as many a
statement as the bound serves whole, so no key's holders are cut; and the read narrows
by the sort key and the person-keys index. Over a fake client: however many chunks are
read again, no more than four statements run at once."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now_ms
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.store import entity_records as store
from tests.unit import item_link_rows as rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "acme"
PAIR = ("people", "person")
SPEC = EntitySpec(key_pattern="[a-z0-9]{2,20}", names=["name"], person=True)


def _row(
    key: str,
    person_keys: list[str],
    *,
    ns: str = "people",
    kind: str = "person",
    org: str = ORG,
    days: int = 0,
    retired_days: int | None = None,
) -> dict[str, Any]:
    now = naive_utc_now_ms()
    r = ek.record_input(org, kind, SPEC, key=key, names=["Ada"])
    row = store.record_row(
        org,
        ns,
        kind,
        f"stream:{key}",
        r,
        actor="process:entity-import",
        source_class="external",
        first_seen=now - timedelta(days=days),
        now=now,
        version=1,
        digest="d",
    )
    row["person_keys"] = person_keys
    if retired_days is not None:
        row["state"] = "retired"
        row["retired_at"] = now - timedelta(days=retired_days)
    return row


async def _held(ch: Any, keys: list[str], *, pool: int = 10) -> dict[str, Any]:
    found = await store.person_holders(
        ORG, [PAIR, ("people-hr", "person")], keys, history_days=30, pool=pool, ch=ch
    )
    return {k: sorted((h.address, h.origin) for h in hs) for k, hs in found.items()}


async def _stored(tmp_path: Path) -> KeptCH:
    ch = rows.kept(tmp_path, ddl("entity_records"))
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            _row("ada", ["k-1"], days=3),
            _row("bea", ["k-1", "k-2"]),
            _row("cy", ["k-2"], ns="people-hr"),
            _row("dee", ["k-2"], retired_days=90),
            _row("eve", ["k-2"], retired_days=3),
            _row("fay", ["k-1"], kind="team"),
            _row("gus", ["k-1"], ns="ops"),
            _row("hal", ["k-1"], org="other"),
        ],
    )
    return ch


@needs_clickhouse
async def test_a_key_finds_the_served_holders_of_the_asked_kinds(tmp_path: Path) -> None:
    ch = await _stored(tmp_path)
    assert await _held(ch, ["k-1", "k-2", "k-none"]) == {
        "k-1": [("entity:person/ada", "stream:ada"), ("entity:person/bea", "stream:bea")],
        "k-2": [
            ("entity:person/bea", "stream:bea"),
            ("entity:person/cy", "stream:cy"),
            ("entity:person/eve", "stream:eve"),
        ],
    }
    by_key = await store.person_holders(
        ORG,
        [PAIR],
        ["k-1"],
        history_days=30,
        pool=10,
        ch=ch,  # type: ignore[arg-type]
    )
    (ada,) = [h for h in by_key["k-1"] if h.address == "entity:person/ada"]
    assert (ada.namespace, ada.kind, ada.person_keys) == ("people", "person", ("k-1",))
    assert ada.first_seen < naive_utc_now_ms() - timedelta(days=2)


@needs_clickhouse
async def test_each_key_serves_at_most_its_pool(tmp_path: Path) -> None:
    ch = await _stored(tmp_path)
    found = await _held(ch, ["k-1", "k-2"], pool=1)
    assert [len(found["k-1"]), len(found["k-2"])] == [1, 1]


class _Counted:
    """`KeptCH`, keeping each read's parameters."""

    def __init__(self, ch: KeptCH) -> None:
        self.ch = ch
        self.reads: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append(params)
        return await self.ch.query_all(sql, params)


@needs_clickhouse
async def test_keys_whose_holders_reach_the_bound_are_read_again_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # three rows a statement: k-2's holders fill it, so each key is read again alone, and
    # k-2's three holders never take the room of k-1's two
    monkeypatch.setattr(store, "PERSON_HOLDERS_READ_MAX", 3)
    ch = _Counted(await _stored(tmp_path))
    found = await _held(ch, ["k-1", "k-2"], pool=2)
    assert [(r["keys"], r["limit"]) for r in ch.reads] == [
        (["k-1", "k-2"], 3),
        (["k-1"], 2),
        (["k-2"], 2),
    ]
    assert [len(found["k-1"]), len(found["k-2"])] == [2, 2]
    # holders under the bound are read once
    ch.reads.clear()
    assert len((await _held(ch, ["k-1", "k-none"], pool=2))["k-1"]) == 2
    assert [r["keys"] for r in ch.reads] == [["k-1", "k-none"]]


class _Overlap:
    """Answers each holders statement with one holder of each of its keys, up to its
    limit, and keeps the most statements that ran at once."""

    def __init__(self) -> None:
        self.running = self.most = 0
        self.reads: list[list[str]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.running += 1
        self.most = max(self.most, self.running)
        self.reads.append(params["keys"])
        await asyncio.sleep(0)
        self.running -= 1
        held = [
            {
                "pk": k,
                "namespace": "people",
                "kind": "person",
                "key": f"p{n}",
                "origin": "stream:chat",
                "first_seen": naive_utc_now_ms(),
                "person_keys": [k],
            }
            for n, k in enumerate(params["keys"])
        ]
        return held[: params["limit"]]


async def test_keys_read_again_from_many_chunks_run_four_statements_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # two rows a statement: every chunk of the 5,000 keys fills its statement, and each is
    # read again two keys a statement, in a pass that runs no more statements at once
    monkeypatch.setattr(store, "PERSON_HOLDERS_READ_MAX", 2)
    keys = [f"{n:064x}" for n in range(5_000)]
    overlap = _Overlap()
    ch: Any = overlap
    found = await store.person_holders(ORG, [PAIR], keys, history_days=30, pool=1, ch=ch)
    assert sorted(found) == keys
    assert overlap.most == store.PERSON_HOLDERS_AT_ONCE
    # the chunks first, then their keys again
    chunks = [len(part) for part in overlap.reads if len(part) > 2]
    assert len(chunks) > store.PERSON_HOLDERS_AT_ONCE and sum(chunks) == len(keys)
    again = overlap.reads[len(chunks) :]
    assert max(map(len, again)) == 2 and sorted(k for part in again for k in part) == keys


@needs_clickhouse
async def test_no_pair_or_no_key_reads_nothing(tmp_path: Path) -> None:
    counted = _Counted(await _stored(tmp_path))
    ch: Any = counted
    assert await store.person_holders(ORG, [], ["k-1"], history_days=30, pool=5, ch=ch) == {}
    assert await store.person_holders(ORG, [PAIR], [], history_days=30, pool=5, ch=ch) == {}
    assert counted.reads == []


@needs_clickhouse
async def test_the_read_narrows_by_the_sort_key_and_the_person_keys_index(
    tmp_path: Path,
) -> None:
    ch = await _stored(tmp_path)
    params = {
        "org": ORG,
        "pairs": [PAIR],
        "keys": ["k-1"],
        "history_days": 30,
        "pool": 65,
        "limit": 65,
    }
    plan = "\n".join(
        r["explain"]
        for r in await ch.query_all(f"EXPLAIN indexes = 1 {store._PERSON_HOLDERS}", params)
    )
    primary = plan.split("PrimaryKey", 1)[1].split("Condition:", 1)[0]
    assert re.findall(r"^[\s│]+(\w+)$", primary.split("Keys:", 1)[1], re.M) == [
        "org",
        "namespace",
        "kind",
    ]
    assert "Name: idx_person_keys" in plan
