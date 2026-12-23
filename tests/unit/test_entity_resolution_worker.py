"""The entity suggestion pass and its worker: a pass writes each planned pair once with
its evidence, under the pass's own actor; a rerun of the same window writes nothing; a
decided or dropped pair stays shut until its drop ages out, every version of it then
deleted; the open suggestions are capped; the watermark is written last and only when it
moved; the walk leaves out refused orgs, resumes past the last namespace it finished and
stops behind at its deadline; nothing is written before the fleet holds the table; and a
window of changed records takes a few statements per kind, never one per record."""

from __future__ import annotations

import dataclasses
import re
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import key
from server.memory.app import entity_suggest_pass as sp
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, pair_ends
from server.memory.domain.entity_suggest import (
    ACTOR,
    DROPPED_KEEP_DAYS,
    Cursor,
    PairCut,
    PairRow,
)
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from server.memory.workers import entity_resolution
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
T0 = datetime(2026, 12, 1)
SPEC = EntitySpec(key_pattern="[a-z][a-z0-9 -]{1,62}", suggest_min_score=0.6)
EMAIL = "email:4f0c"


def _record(
    k: str,
    *names: str,
    ns: str = "eng",
    origin: str = "catalog:people/list",
    match: Sequence[str] = (),
    version: int = 1,
) -> EntityRecord:
    return EntityRecord(
        namespace=ns,
        kind="service",
        key=k,
        origin=origin,
        partition="",
        names=names or (k,),
        name_keys=(),
        aliases=(),
        match_keys=tuple(match),
        attributes={},
        state="live",
        retired_at=None,
        first_seen=T0,
        last_seen=T0,
        version=version,
    )


class World:
    """The stores one pass reads and writes, in memory: each `entity_pairs` row keeps
    every version, and a read takes the newest of each key, as FINAL does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.namespaces: list[tuple[str, str]] = [(ORG, "eng")]
        self.refused: list[str] = []
        self.kinds: dict[str, EntitySpec] = {"service": SPEC}
        self.records: list[EntityRecord] = []
        # (namespace, address, version) of each live mention link
        self.mentions: list[tuple[str, str, int]] = []
        self.aliased: set[str] = set()
        self.co: dict[frozenset[str], int] = {}
        self.versions: list[dict[str, Any]] = []
        self.marks: dict[str, pairs_store.Watermark] = {}
        self.marks_written: list[str] = []
        self.calls: list[str] = []
        self.now = time.time_ns()

        async def work_refused() -> list[str]:
            return list(self.refused)

        async def next_entity_namespace(
            org: str, ns: str, refused: Sequence[str]
        ) -> tuple[str, str] | None:
            return next(
                (at for at in sorted(self.namespaces) if at > (org, ns) and at[0] not in refused),
                None,
            )

        async def load_entity_kinds(org: str, ns: str) -> dict[str, EntitySpec]:
            return self.kinds

        async def mention_forms_since(
            org: str, ns: str, after: int, *, limit: int
        ) -> list[entity_link_reads.MentionForm]:
            newest: dict[str, int] = {}
            for n, a, v in self.mentions:
                if n == ns and v > after:
                    newest[a] = max(v, newest.get(a, 0))
            ordered = sorted(newest.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
            return [entity_link_reads.MentionForm(a, v) for a, v in ordered]

        async def entity_alias_rows(
            org: str, keys: Sequence[int], readable: Sequence[str]
        ) -> list[entity_link_reads.AliasRow]:
            return [
                entity_link_reads.AliasRow(key(org, a), "eng", a, a, a, "external_key")
                for a in self.aliased
                if key(org, a) in keys
            ]

        async def owned_alias_addresses(
            org: str, ns: str, owners: Sequence[str]
        ) -> dict[str, list[str]]:
            return {}

        async def co_mentions_many(
            org: str, ns: str, pairs: Sequence[tuple[Sequence[int], Sequence[int]]]
        ) -> list[int]:
            by_key = {key(org, a): a for ends in self.co for a in ends}
            return [
                self.co.get(frozenset({by_key.get(lk[0], ""), by_key.get(rk[0], "")}), 0)
                for lk, rk in pairs
            ]

        async def changed_since(
            org: str, ns: str, after: int, *, limit: int, **kw: Any
        ) -> list[EntityRecord]:
            rows = [r for r in self.records if r.namespace == ns and r.version > after]
            return sorted(rows, key=lambda r: r.version)[:limit]

        async def by_keys(
            org: str, nss: Sequence[str], kind: str, keys: Sequence[str], **kw: Any
        ) -> list[EntityRecord]:
            return [r for r in self.records if r.namespace in nss and r.key in keys]

        async def by_name_keys(
            org: str, ns: str, kind: str, queries: Sequence[Sequence[str]], **kw: Any
        ) -> list[list[EntityRecord]]:
            self.calls.append("by_name_keys")
            return [[r for r in self.records if r.namespace == ns] for _ in queries]

        async def holders_by_match_key(
            org: str, ns: str, kind: str, mks: Sequence[str], **kw: Any
        ) -> dict[str, list[EntityRecord]]:
            self.calls.append("holders")
            out: dict[str, list[EntityRecord]] = {}
            for m in mks:
                held = [r for r in self.records if r.namespace == ns and m in r.match_keys]
                if held:
                    out[m] = held
            return out

        async def read_watermark(org: str, ns: str, **kw: Any) -> pairs_store.Watermark:
            return self.marks.get(ns, pairs_store.Watermark())

        async def write_watermark(org: str, ns: str, w: pairs_store.Watermark, **kw: Any) -> None:
            self.marks[ns] = w
            self.marks_written.append(ns)

        async def insert(rows: Sequence[dict[str, Any]], **kw: Any) -> None:
            if rows:
                self.calls.append("insert")
            for r in rows:
                assert set(r) == set(pairs_store.COLUMNS)
            self.versions += [dict(r) for r in rows]

        async def pairs_of(
            org: str, ns: str, kind: str, ends: Sequence[str], **kw: Any
        ) -> list[PairRow]:
            return [r for r in self.rows(ns) if r.left in ends or r.right in ends]

        async def open_for_mentions(
            org: str, ns: str, kind: str, mentions: Sequence[str], **kw: Any
        ) -> list[PairRow]:
            return [
                r
                for r in await pairs_of(org, ns, kind, mentions)
                if not r.decision_id and r.state == "open"
            ]

        async def open_total(org: str, ns: str, **kw: Any) -> int:
            return len([r for r in self.rows(ns) if not r.decision_id and r.state == "open"])

        async def oldest_open(org: str, ns: str, n: int, **kw: Any) -> list[PairRow]:
            rows = [r for r in self.rows(ns) if not r.decision_id and r.state == "open"]
            return sorted(rows, key=lambda r: (r.opened_at, r.left, r.right))[:n]

        async def expired_dropped(
            org: str, ns: str, *, keep_days: int, limit: int, **kw: Any
        ) -> list[PairCut]:
            cut = self.now - keep_days * 86_400 * 10**9
            return [
                PairCut(r.kind, r.left, r.right, r.version)
                for r in self.rows(ns)
                if not r.decision_id and r.state == "dropped" and r.version < cut
            ][:limit]

        async def delete_suggestions(org: str, ns: str, cuts: Sequence[PairCut], **kw: Any) -> None:
            gone = {(c.kind, c.left, c.right): c.version for c in cuts}
            self.versions = [
                v
                for v in self.versions
                if v["decision_id"]
                or v["version"] > gone.get((v["kind"], v["left_address"], v["right_address"]), -1)
            ]

        for module, name, fake in [
            (sp.org_registry, "work_refused", work_refused),
            (sp.org_registry, "takes_work", lambda org, refused: org not in refused),
            (sp.namespace_ontology, "next_entity_namespace", next_entity_namespace),
            (sp.namespace_ontology, "load_entity_kinds", load_entity_kinds),
            (entity_link_reads, "mention_forms_since", mention_forms_since),
            (entity_link_reads, "entity_alias_rows", entity_alias_rows),
            (entity_link_reads, "owned_alias_addresses", owned_alias_addresses),
            (entity_link_reads, "co_mentions_many", co_mentions_many),
            (records_store, "changed_since", changed_since),
            (records_store, "by_keys", by_keys),
            (records_store, "by_name_keys", by_name_keys),
            (records_store, "holders_by_match_key", holders_by_match_key),
            (pairs_store, "read_watermark", read_watermark),
            (pairs_store, "write_watermark", write_watermark),
            (pairs_store, "insert", insert),
            (pairs_store, "pairs_of", pairs_of),
            (pairs_store, "open_for_mentions", open_for_mentions),
            (pairs_store, "open_total", open_total),
            (pairs_store, "oldest_open", oldest_open),
            (pairs_store, "expired_dropped", expired_dropped),
            (pairs_store, "delete_suggestions", delete_suggestions),
        ]:
            monkeypatch.setattr(module, name, fake)

    def rows(self, ns: str = "eng") -> list[PairRow]:
        """The newest version of each key, as FINAL reads it."""
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for v in self.versions:
            if v["namespace"] != ns:
                continue
            at = (v["kind"], v["left_address"], v["right_address"], v["decision_id"])
            if at not in newest or v["version"] >= newest[at]["version"]:
                newest[at] = v
        return [pairs_store._row(v) for v in newest.values()]

    def suggestions(self, ns: str = "eng") -> dict[tuple[str, str], PairRow]:
        return {r.ends: r for r in self.rows(ns) if not r.decision_id}

    def age(self, days: int) -> None:
        """Move every stored version `days` into the past."""
        for v in self.versions:
            v["version"] -= days * 86_400 * 10**9


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    yield World(monkeypatch)


def _twins(world: World) -> tuple[EntityRecord, EntityRecord]:
    a = _record("billing", "Billing API", version=10)
    b = _record("billing-v2", "billing-api", version=11)
    world.records += [a, b]
    return a, b


async def _pass(world: World, ns: str = "eng") -> sp.NamespaceOutcome:
    return await sp.namespace_pass(None, ORG, ns)  # type: ignore[arg-type]


async def test_a_pass_writes_each_pair_with_its_evidence_as_its_own(world: World) -> None:
    a, b = _twins(world)
    world.mentions.append(("eng", "entity:service/billing api", 5))
    world.co[frozenset({a.address, b.address})] = 3

    done = await _pass(world)

    got = world.suggestions()
    record_pair = got[pair_ends(a.address, b.address)]
    assert (record_pair.pair_kind, record_pair.state, record_pair.name_score) == (
        "record_record",
        "open",
        1.0,
    )
    assert record_pair.co_mentions == 3 and record_pair.shared_keys == ()
    mention_pairs = [r for r in got.values() if r.pair_kind == "mention_record"]
    assert {r.left for r in mention_pairs} | {r.right for r in mention_pairs} >= {
        "entity:service/billing api"
    }
    assert {v["actor"] for v in world.versions} == {ACTOR}
    assert {v["source_class"] for v in world.versions} == {"derived"}
    assert done.opened == len(got) == 3
    assert world.marks["eng"] == pairs_store.Watermark(5, 11)


async def test_a_rerun_of_the_same_window_writes_nothing(world: World) -> None:
    _twins(world)
    world.mentions.append(("eng", "entity:service/billing api", 5))
    await _pass(world)
    written = len(world.versions)
    world.marks.clear()
    done = await _pass(world)
    assert len(world.versions) == written
    assert (done.opened, done.refreshed) == (0, 0)


async def test_new_evidence_writes_a_version_that_keeps_when_it_opened(world: World) -> None:
    a, b = _twins(world)
    await _pass(world)
    opened = world.suggestions()[pair_ends(a.address, b.address)].opened_at
    world.co[frozenset({a.address, b.address})] = 2
    world.marks.clear()
    done = await _pass(world)
    row = world.suggestions()[pair_ends(a.address, b.address)]
    assert (row.co_mentions, row.opened_at, done.refreshed) == (2, opened, 1)


async def test_a_decided_or_dropped_pair_is_not_opened_again(world: World) -> None:
    a, b = _twins(world)
    await _pass(world)
    [row] = world.suggestions().values()
    for state in ("decided", "dropped"):
        world.versions.append(
            pairs_store.restated_row(
                ORG,
                row,
                state=state,
                reason="",
                version=time.time_ns(),
                actor=ACTOR,
                source_class="derived",
            )
        )
        world.marks.clear()
        assert (await _pass(world)).opened == 0
        assert world.suggestions()[row.ends].state == state


async def test_a_pair_under_a_decision_is_left(world: World) -> None:
    a, b = _twins(world)
    left, right = pair_ends(a.address, b.address)
    decision = {c: None for c in pairs_store.COLUMNS} | {
        "org": ORG,
        "namespace": "eng",
        "kind": "service",
        "left_address": left,
        "right_address": right,
        "decision_id": "d1",
        "pair_kind": "record_record",
        "state": "different",
        "name_score": 0.0,
        "shared_keys": [],
        "co_mentions": 0,
        "person_keys": [],
        "keep": "",
        "reason": "",
        "opened_at": T0,
        "version": 1,
    }
    world.versions.append(decision)
    assert (await _pass(world)).opened == 0
    assert world.suggestions() == {}


async def test_a_dropped_pair_ages_out_whole_then_may_open_again(world: World) -> None:
    _twins(world)
    await _pass(world)
    [row] = world.suggestions().values()
    world.versions.append(
        pairs_store.restated_row(
            ORG,
            row,
            state="dropped",
            reason="outranked",
            version=time.time_ns(),
            actor=ACTOR,
            source_class="derived",
        )
    )
    world.age(DROPPED_KEEP_DAYS - 1)
    world.marks.clear()
    assert (await _pass(world)).aged_out == 0
    world.age(2)
    world.marks.clear()
    done = await _pass(world)
    assert done.aged_out == 1
    # every version of the row is gone, the open one under the drop too
    assert world.versions == []
    world.marks.clear()
    assert (await _pass(world)).opened == 1
    assert world.suggestions()[row.ends].state == "open"


async def test_the_cap_drops_the_oldest_open_suggestions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        sp.metrics, "record_entity_suggestions", lambda s, n: counted.append((s, n))
    )
    monkeypatch.setattr(settings, "knowledge_entity_suggestions_max", 100)
    for i in range(102):
        world.records.append(_record(f"svc-{i:03}", f"Service {i:03}", version=i + 1))
    world.mentions += [("eng", f"entity:service/service {i:03}", i + 1) for i in range(102)]
    done = await _pass(world)
    assert done.dropped_over_cap == done.opened - 100 > 0
    rows = world.suggestions().values()
    assert len([r for r in rows if r.state == "open"]) == 100
    assert {r.reason for r in rows if r.state == "dropped"} == {"over_cap"}
    assert ("dropped", done.dropped_over_cap) in counted


async def test_the_watermark_is_written_only_when_it_moved(world: World) -> None:
    _twins(world)
    await _pass(world)
    assert world.marks_written == ["eng"]
    await _pass(world)
    assert world.marks_written == ["eng"]


async def test_a_pass_cut_before_its_watermark_writes_the_same_rows_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _twins(world)

    async def cut(*_: Any, **__: Any) -> None:
        raise RuntimeError("cut")

    real = pairs_store.write_watermark
    monkeypatch.setattr(pairs_store, "write_watermark", cut)
    with pytest.raises(RuntimeError):
        await _pass(world)
    first = world.rows()
    monkeypatch.setattr(pairs_store, "write_watermark", real)
    await _pass(world)
    assert world.rows() == first


async def test_a_kind_the_namespace_cannot_read_is_skipped(world: World) -> None:
    _twins(world)
    world.kinds = {}
    assert await _pass(world) == sp.NamespaceOutcome()
    assert world.versions == [] and world.marks_written == []


# --- the walk -------------------------------------------------------------------------------


async def test_the_walk_leaves_out_refused_orgs_and_resumes_past_the_last_done(
    world: World,
) -> None:
    world.namespaces = [(ORG, "eng"), (ORG, "ops"), ("other", "eng")]
    world.refused = ["other"]
    seen: list[str] = []
    real = sp.namespace_pass

    async def spy(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        seen.append(f"{org}/{ns}")
        return await real(ch, org, ns)

    sp.namespace_pass = spy  # type: ignore[assignment]
    try:
        got = await sp.run(None, Cursor(ORG, "eng"), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    finally:
        sp.namespace_pass = real  # type: ignore[assignment]
    assert seen == ["acme/ops"]
    assert got.cursor == Cursor() and not got.behind


async def test_a_walk_past_its_deadline_is_behind(world: World) -> None:
    got = await sp.run(None, Cursor(), deadline=time.monotonic() - 1)  # type: ignore[arg-type]
    assert got.behind and got.namespaces == 0 and got.cursor == Cursor()


async def test_a_transient_error_is_retried_then_the_namespace_skipped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import BackendUnavailableError

    tries: list[int] = []

    async def flaky(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        tries.append(1)
        raise BackendUnavailableError("down")

    noted: list[str] = []
    monkeypatch.setattr(sp, "namespace_pass", flaky)
    monkeypatch.setattr(sp, "_BACKOFF_S", 0.0)
    monkeypatch.setattr(sp.pass_context, "note_failure", lambda e, what="": noted.append(what))
    got = await sp.run(None, Cursor(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert len(tries) == 3 and noted == ["entity_resolution.namespace"]
    assert got.namespaces == 0


async def test_the_worker_waits_for_the_fleet_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines

    async def behind(ch: Any, migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at", behind)
    _twins(world)
    got = await entity_resolution.run_pass(RecordingCH())  # type: ignore[arg-type]
    assert got == {"waiting": "fleet"}
    assert world.versions == []


# --- statements -----------------------------------------------------------------------------


def test_every_read_by_ends_takes_two_index_branches_and_no_or_across_the_ends() -> None:
    for sql in (pairs_store.PAIRS_OF, pairs_store.OPEN_FOR_MENTIONS):
        flat = " ".join(sql.split())
        assert flat.count("UNION ALL") == 1
        assert "left_address IN {ends:Array(String)}" in flat
        assert "right_address IN {ends:Array(String)} AND left_address NOT IN" in flat
        assert flat.startswith("SELECT * FROM (") and flat.endswith(
            f"LIMIT {pairs_store.PAIRS_READ_MAX}"
        )
    for sql in (
        pairs_store.PAIRS_OF,
        pairs_store.OPEN_FOR_MENTIONS,
        pairs_store.OPEN_SUGGESTION_FORMS,
        pairs_store.DECISIONS_AMONG,
    ):
        assert not re.search(r"left_address IN [^)]* OR right_address", sql)


def test_aged_out_rows_are_deleted_up_to_their_own_cut_and_decisions_never() -> None:
    flat = " ".join(pairs_store.DELETE_SUGGESTIONS.split())
    assert "decision_id = ''" in flat
    assert "version <= transform(" in flat
    assert "lightweight_deletes_sync = 2" in flat


async def test_a_window_of_changed_records_takes_a_few_statements_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2,000 changed records, each holding a key three records of one origin share: the
    pools take one statement per 200 records, the holders one per 1,000 keys, the
    co-mentions one per 500 pairs, and each record's pool is what a one-query read
    serves it."""
    recs = [
        _record(f"svc-{i:04}", f"svc {i:04}", match=[f"email:{i // 3:04}"], version=i + 1)
        for i in range(2_000)
    ]
    stored = {r.address: dataclasses.asdict(r) for r in recs}

    def holders(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {**row, "mk": m}
            for m in params["mks"]
            for row in stored.values()
            if m in row["match_keys"]
        ]

    ch = (
        RecordingCH()
        .on("ARRAY JOIN {queries", [])
        .on("arrayIntersect(match_keys, {mks", holders)
        .on("FROM loom.address_alias_owners FINAL", [])
        .on("FROM loom.item_link_ends FINAL", [])
        .install(monkeypatch)
    )

    async def changed(*_: Any, **__: Any) -> list[EntityRecord]:
        return recs

    async def none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def kinds(*_: Any) -> dict[str, EntitySpec]:
        return {"service": SPEC}

    monkeypatch.setattr(sp.namespace_ontology, "load_entity_kinds", kinds)
    monkeypatch.setattr(records_store, "changed_since", changed)
    monkeypatch.setattr(entity_link_reads, "mention_forms_since", none)
    monkeypatch.setattr(pairs_store, "pairs_of", none)
    monkeypatch.setattr(pairs_store, "read_watermark", lambda *a, **k: _zero())
    monkeypatch.setattr(pairs_store, "write_watermark", none)
    monkeypatch.setattr(pairs_store, "insert", none)
    monkeypatch.setattr(pairs_store, "open_total", lambda *a, **k: _zero_int())
    monkeypatch.setattr(pairs_store, "expired_dropped", none)

    await sp.namespace_pass(ch, ORG, "eng")  # type: ignore[arg-type]

    def count(needle: str) -> int:
        return len([c for c in ch.calls if needle in c.sql])

    # 667 keys, 1,999 pairs (three of each key's three holders, one of the last two)
    assert count("ARRAY JOIN {queries") == 10
    assert count("arrayIntersect(match_keys, {mks") == 1
    assert count("FROM loom.item_link_ends FINAL") == 4
    assert count("FROM loom.address_alias_owners FINAL") == 4
    [first] = [c for c in ch.calls if "ARRAY JOIN {queries" in c.sql][:1]
    assert len(first.params["queries"]) == records_store.NAME_QUERIES_MAX


async def _zero() -> pairs_store.Watermark:
    return pairs_store.Watermark()


async def _zero_int() -> int:
    return 0


async def test_a_retracted_alias_names_no_end_of_a_pair() -> None:
    """A record end is its address and the live aliases it owns: the owner-keyed alias
    read keeps no tombstone, so a document that mentions only a retracted alias gives
    the pair no co-mention."""
    ch = RecordingCH().on(
        "FINAL",
        [{"namespace": "eng", "owner_uri": "entity:service/billing", "alias_address": "x"}],
    )
    from server.knowledge.store import item_links

    await item_links.owned_alias_addresses(ORG, [("eng", "entity:service/billing")], ch=ch)  # type: ignore[arg-type]
    [stmt] = ch.calls
    assert "AND removed = 0" in " ".join(stmt.sql.split())
    owned = {"entity:service/billing": ["entity:service/pay"]}
    assert sp._end_keys(ORG, "entity:service/billing", "", owned) == [
        key(ORG, "entity:service/billing"),
        key(ORG, "entity:service/pay"),
    ]
    assert sp._end_keys(ORG, "entity:service/billing", "", {}) == [
        key(ORG, "entity:service/billing")
    ]
    mention = "entity:service/billing api"
    assert sp._end_keys(ORG, mention, mention, owned) == [key(ORG, mention)]
