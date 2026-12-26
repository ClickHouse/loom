"""Entity record statements and writes: every read takes FINAL and one history window
text, the owners read decides, the row builder fills every column, a key read serves
every record asked for and a match-key read bounds each key's holders alone; a write
waits for the fleet and the link writers, a person kind's for the person erasure too,
refuses what no record of the kind can be and an actor that is no pipeline's, refuses a
record of a person an erasure keeps out, refuses a record its kind's stored spec does
not take or that holds a contact in clear, holds the kind's lease around the owners read
so two origins racing for one key cannot both write it, refuses a key another origin
owns live, stores only new or changed records with their aliases first, and keeps a
record's first sighting."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash, leases
from server.core.errors import OverloadedError, ValidationError
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import item_links_write, suppression
from server.knowledge.domain.item_links import AliasAssertion, AliasReason
from server.memory.app import entity_key
from server.memory.app import entity_records as app
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import (
    ENTITY_PERSON_MIGRATION,
    ENTITY_RECORDS_MIGRATION,
    EntitySpec,
)
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_records as store
from tests.unit.ch_fake import RecordingCH

T0 = datetime(2026, 5, 1, 12, 0, 0)
SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["title"],
    match_keys=[{"name": "ticket"}],  # type: ignore[list-item]
    identity_attributes=["tier"],
)
ORIGIN = "catalog:repos/list"
ACTOR = cli_actor("entity-import")  # a pipeline's own actor


@pytest.fixture(autouse=True)
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def _record(key: str, **fields: Any) -> ek.RecordInput:
    return ek.record_input("acme", "service", SERVICE, key=key, **fields)


# ---- statements ----


def test_the_row_builder_fills_every_column() -> None:
    row = store.record_row(
        "acme",
        "eng",
        "service",
        ORIGIN,
        _record("billing", names=["Billing"], match_values={"ticket": ["BILL"]}),
        actor=ACTOR,
        source_class="external",
        first_seen=T0,
        now=T0,
        version=7,
        digest="d",
    )
    assert tuple(row) == store.COLUMNS
    assert (row["user_id"], row["session_id"], row["agent"]) == ("-", "-", "-")
    assert row["state"] == "live" and row["retired_at"] is None


async def test_the_owners_read_decides_in_order_on_the_sort_key() -> None:
    ch = RecordingCH().on(
        "SELECT key, origin",
        [
            {
                "key": "billing",
                "origin": ORIGIN,
                "state": "live",
                "digest": "d",
                "first_seen": T0,
                "version": 3,
            }
        ],
    )
    got = await store.owners("acme", "eng", "service", ["billing", "billing"], ch=ch)  # type: ignore[arg-type]
    assert got == {"billing": store.Owner(ORIGIN, "live", "d", T0, 3)}
    (stmt,) = ch.statements("SELECT key, origin")
    assert "FROM loom.entity_records FINAL" in stmt.sql
    assert stmt.params == {"org": "acme", "ns": "eng", "kind": "service", "keys": ["billing"]}


async def test_every_served_read_applies_the_history_window() -> None:
    ch = RecordingCH().on("FROM loom.entity_records FINAL", [])
    await store.by_keys("acme", ["eng"], "service", ["billing"], history_days=30, ch=ch)  # type: ignore[arg-type]
    await store.by_match_keys(
        "acme",
        ["eng"],
        "service",
        ["ticket:ab"],
        history_days=30,
        limit=9,
        ch=ch,  # type: ignore[arg-type]
    )
    by_keys, by_match = ch.statements("FROM loom.entity_records FINAL")
    for stmt in (by_keys, by_match):
        assert store.LIVE_WINDOW in stmt.sql and stmt.params["history_days"] == 30
    assert (
        "namespace IN {nss:Array(String)} AND kind = {kind:String} AND key IN {keys:Array(String)}"
        in by_keys.sql
    )
    assert "hasAny(match_keys, {mks:Array(String)})" in by_match.sql
    assert "LIMIT {limit:UInt32} BY mk, namespace" in by_match.sql
    assert by_match.params["limit"] == 9


def _row(ns: str, key: str, **over: Any) -> dict[str, Any]:
    return {
        "namespace": ns,
        "kind": "service",
        "key": key,
        "origin": ORIGIN,
        "partition": "",
        "names": [],
        "name_keys": [],
        "aliases": [],
        "match_keys": [],
        "person_keys": [],
        "attributes": {},
        "state": "live",
        "retired_at": None,
        "first_seen": T0,
        "last_seen": T0,
        "version": 1,
        "source_class": "external",
    } | over


async def test_a_key_read_serves_every_record_asked_for() -> None:
    """More keys than one resolution's addresses, in chunks: each statement binds the
    namespaces once and a chunk of keys, never their product, and its limit is the
    namespaces times its keys, which FINAL on the sort key never exceeds."""

    def held(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["limit"] == len(params["nss"]) * len(params["keys"])
        return [_row(ns, k) for ns in params["nss"] for k in params["keys"]]

    ch = RecordingCH().on("FROM loom.entity_records FINAL", held)
    nss = [f"ns-{i}" for i in range(7)]
    keys = [f"service-{i:04}-{'x' * 40}" for i in range(1_500)]
    got = await store.by_keys("acme", nss[::-1], "service", keys, history_days=30, ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) > 1
    assert all(c.params["nss"] == nss for c in ch.calls)
    assert sorted(k for c in ch.calls for k in c.params["keys"]) == keys
    assert sorted((r.namespace, r.key) for r in got) == sorted((n, k) for n in nss for k in keys)
    assert {r.source_class for r in got} == {"external"}  # the writer's class, as stored


async def test_a_match_key_read_bounds_the_holders_of_each_key_in_each_namespace() -> None:
    """One statement binds every namespace; the holders come back by namespace and key."""
    ch = RecordingCH().on(
        "FROM loom.entity_records FINAL",
        [
            _row("eng", "a", mk="ticket:1", match_keys=["ticket:1", "ticket:2"]),
            _row("eng", "b", mk="ticket:1", match_keys=["ticket:1"]),
            _row("ops", "c", mk="ticket:1", match_keys=["ticket:1"]),
            _row("eng", "a", mk="ticket:2", match_keys=["ticket:1", "ticket:2"]),
        ],
    )
    got = await store.by_match_keys(
        "acme",
        ["ops", "eng"],
        "service",
        ["ticket:2", "ticket:1"],
        history_days=1,
        limit=9,
        ch=ch,  # type: ignore[arg-type]
    )
    assert {at: [r.key for r in rs] for at, rs in got.items()} == {
        ("eng", "ticket:1"): ["a", "b"],
        ("ops", "ticket:1"): ["c"],
        ("eng", "ticket:2"): ["a"],
    }
    (stmt,) = ch.statements("FROM loom.entity_records FINAL")
    assert "ARRAY JOIN arrayIntersect(match_keys, {mks:Array(String)}) AS mk" in stmt.sql
    assert stmt.params["mks"] == ["ticket:1", "ticket:2"]
    assert stmt.params["nss"] == ["eng", "ops"]


async def test_a_read_with_nothing_to_find_sends_no_statement() -> None:
    ch = RecordingCH()
    assert await store.by_keys("acme", [], "service", ["k"], history_days=30, ch=ch) == []  # type: ignore[arg-type]
    assert await store.by_keys("acme", ["eng"], "service", [], history_days=30, ch=ch) == []  # type: ignore[arg-type]
    assert (
        await store.by_match_keys("acme", [], "service", ["k"], history_days=1, limit=1, ch=ch)  # type: ignore[arg-type]
        == {}
    )
    assert ch.calls == []


# ---- writes ----


class Records:
    """loom.entity_records as the writer sees it: the newest row per key, and every lease,
    owners read, alias assertion and insert in order. The lease is one lock, as the
    cluster lease is across replicas, and the owners read answers what the table held
    when it was sent, a turn of the loop later."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, Any]] = []
        self.fleet = True
        self.person_fleet = True
        self.links = True
        self.kept_out: list[str] | None = []  # email hashes; None: the entries are unreadable
        self.keep_out_reads = 0
        # The ids of the keep-out entries each later compare reads, in turn: the entry
        # read first ("e1") until the list runs out.
        self.entry_ids: list[frozenset[str] | None] = []
        self.kinds: dict[str, EntitySpec] = {"service": SERVICE}
        self.ensured = 0
        self.sources: list[str] = []
        self.leases: list[str] = []
        self.busy = False
        self.lock = asyncio.Lock()

        async def fleet_at_cached(migration: int) -> bool:
            gates = {
                ENTITY_RECORDS_MIGRATION: self.fleet,
                ENTITY_PERSON_MIGRATION: self.person_fleet,
            }
            return gates[migration]

        async def suppressor(org: str, ns: str) -> Any:
            self.keep_out_reads += 1
            if self.kept_out is None:
                raise suppression.SuppressionUnreadable(ns)
            person = SimpleNamespace(emails=frozenset(self.kept_out))
            return SimpleNamespace(entries=(SimpleNamespace(entry_id="e1", person=person),))

        async def entry_ids(org: str, ns: str) -> frozenset[str]:
            ids = self.entry_ids.pop(0) if self.entry_ids else frozenset({"e1"})
            self.events.append(("entry_ids", ids))
            if ids is None:
                raise suppression.SuppressionUnreadable(ns)
            return ids

        async def links_open() -> bool:
            return self.links

        async def ensure() -> None:
            self.ensured += 1

        async def entity_kind(org: str, ns: str, kind: str) -> EntitySpec | None:
            return self.kinds.get(kind)

        async def owners(
            org: str, ns: str, kind: str, keys: Sequence[str], **_: Any
        ) -> dict[str, store.Owner]:
            self.events.append(("owners", sorted(keys)))
            held = {
                k: store.Owner(r["origin"], r["state"], r["digest"], r["first_seen"], r["version"])
                for k, r in self.rows.items()
                if k in keys
            }
            await asyncio.sleep(0)
            return held

        async def insert(rows: Sequence[dict[str, Any]], **_: Any) -> None:
            self.events.append(("insert", [r["key"] for r in rows]))
            for r in rows:
                self.rows[r["key"]] = r

        async def assert_aliases(
            org: str,
            ns: str,
            owned: Mapping[str, Sequence[AliasAssertion]],
            **kw: Any,
        ) -> dict[str, Any]:
            self.events.append(("aliases", dict(owned)))
            self.sources.append(kw["source_name"])
            assert kw["reasons"] == {AliasReason.EXTERNAL_KEY, AliasReason.LOOKUP_FORM}
            return {}

        @contextlib.asynccontextmanager
        async def cluster_lease(name: str, **_: Any) -> AsyncIterator[None]:
            if self.busy:
                raise leases.LeaseBusy(name, "replica-b")
            async with self.lock:
                self.events.append(("lease", name))
                self.leases.append(name)
                yield
                self.events.append(("released", name))

        monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
        monkeypatch.setattr(suppression, "suppressor", suppressor)
        monkeypatch.setattr(suppression, "entry_ids", entry_ids)
        monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
        monkeypatch.setattr(item_links_write, "links_open", links_open)
        monkeypatch.setattr(item_links_write, "assert_aliases", assert_aliases)
        monkeypatch.setattr(entity_key, "ensure", ensure)
        monkeypatch.setattr(app, "entity_kind", entity_kind)
        monkeypatch.setattr(store, "owners", owners)
        monkeypatch.setattr(store, "insert", insert)

    def put(
        self,
        rows: Sequence[ek.RecordInput],
        *,
        origin: str = ORIGIN,
        ns: str = "eng",
        kind: str = "service",
        actor: str = ACTOR,
    ) -> Any:
        return app.put_records("acme", ns, kind, origin, rows, actor=actor, source_class="external")

    def writes(self) -> list[tuple[str, Any]]:
        """The alias assertions and inserts, in order, without the lease and owners
        events."""
        return [e for e in self.events if e[0] in ("aliases", "insert")]


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> Records:
    return Records(monkeypatch)


@pytest.mark.parametrize("closed", ["fleet", "links"])
async def test_a_write_waits_for_the_fleet_and_the_link_writers(
    records: Records, closed: str
) -> None:
    setattr(records, closed, False)
    with pytest.raises(OverloadedError) as waiting:
        await records.put([_record("billing")])
    assert waiting.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert records.events == [] and records.ensured == 0


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        ({"ns": "acl-0123456789abcdef01234567"}, "namespace_kind"),
        ({"ns": "crs-0123456789abcdef01234567"}, "namespace_kind"),
        ({"kind": "host"}, "kind_unknown"),
        ({"origin": "manual"}, "origin_invalid"),
        ({"actor": "human:ada@example.com"}, "actor_invalid"),
        ({"actor": "human:ada"}, "actor_invalid"),
        ({"actor": "process:inventory-bot"}, "actor_invalid"),
    ],
)
async def test_a_write_no_record_of_the_kind_can_take_is_refused(
    records: Records, call: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await records.put([_record("billing")], **call)
    assert refused.value.extra["reason"] == reason
    assert records.events == []


PERSON = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["name"],
    match_keys=[{"name": "email", "contact": True}],  # type: ignore[list-item]
    person=True,
)


def _person(key: str, email: str) -> ek.RecordInput:
    return ek.record_input("acme", "person", PERSON, key=key, match_values={"email": [email]})


async def test_a_person_kind_is_written_once_every_replica_erases_its_records(
    records: Records,
) -> None:
    """The person erasure's entity step ships with the migration the gate waits for: a
    replica without it would leave a person's record behind. Other kinds do not wait."""
    records.kinds["person"] = PERSON
    records.person_fleet = False
    with pytest.raises(OverloadedError) as waiting:
        await records.put([_person("ada", "ada@example.com")], kind="person")
    assert waiting.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert records.events == []
    assert (await records.put([_record("billing")])).written == 1
    records.person_fleet = True
    assert (await records.put([_person("ada", "ada@example.com")], kind="person")).written == 1


async def test_a_record_of_a_person_an_erasure_keeps_out_is_refused(records: Records) -> None:
    """The keep-out entries hold each erased email as `person_hash`, the value a record's
    contact match is kept as, whatever its case and spacing."""
    records.kinds["person"] = PERSON
    records.kept_out = [person_hash("acme", "email", "ada@example.com")]
    out = await records.put(
        [_person("ada", " ADA@Example.com "), _person("grace", "grace@example.com")],
        kind="person",
    )
    assert (out.written, out.refused, out.refused_rows) == (1, {"person_excluded": 1}, (0,))
    assert sorted(records.rows) == ["grace"]


@pytest.mark.parametrize("now", [frozenset({"e1", "e2"}), None], ids=["changed", "unreadable"])
async def test_a_chunk_is_stored_only_while_the_keep_out_list_is_the_one_applied(
    records: Records, monkeypatch: pytest.MonkeyPatch, now: frozenset[str] | None
) -> None:
    """An erasure that writes an entry after the list was read may erase the person's
    records before a later chunk lands: under the lease each chunk compares the entries
    first, and one that changed, or cannot be read, stops the write before that chunk."""
    monkeypatch.setattr(app, "CHUNK_RECORDS", 1)
    records.kinds["person"] = PERSON
    records.entry_ids = [frozenset({"e1"}), now]
    with pytest.raises(OverloadedError) as stopped:
        await records.put(
            [_person("ada", "ada@example.com"), _person("grace", "grace@example.com")],
            kind="person",
        )
    assert stopped.value.extra == {"retry_after_s": 30 if now else 60}
    assert "nothing more was written" in str(stopped.value)
    assert [e for e in records.events if e[0] in ("entry_ids", "insert")] == [
        ("entry_ids", frozenset({"e1"})),
        ("insert", ["ada"]),
        ("entry_ids", now),
    ]
    # a write of a kind with no contact reads and compares no entry
    records.events.clear()
    assert (await records.put([_record("billing")])).written == 1
    assert all(e[0] != "entry_ids" for e in records.events)


async def test_an_unreadable_keep_out_list_writes_nothing(records: Records) -> None:
    records.kinds["person"] = PERSON
    records.kept_out = None
    with pytest.raises(OverloadedError) as unread:
        await records.put([_person("ada", "ada@example.com")], kind="person")
    assert unread.value.extra == {"retry_after_s": 60}
    assert "nothing was written" in str(unread.value)
    assert records.events == []
    # a write with no contact in it reads no keep-out list
    reads = records.keep_out_reads
    assert (await records.put([_record("billing")])).written == 1
    assert records.keep_out_reads == reads


async def test_a_write_holds_the_kinds_lease_and_a_busy_one_answers_a_retry(
    records: Records,
) -> None:
    await records.put([_record("billing")])
    name = app.lease_name("acme", "eng", "service")
    assert [e[0] for e in records.events] == ["lease", "owners", "aliases", "insert", "released"]
    assert records.events[0] == ("lease", name) and records.events[-1] == ("released", name)
    assert name != app.lease_name("acme", "eng", "host") != app.lease_name("acme", "ops", "service")
    records.events.clear()
    records.busy = True
    with pytest.raises(OverloadedError) as busy:
        await records.put([_record("billing", names=["Billing v2"])])
    assert busy.value.extra["retry_after_s"] == 30
    assert records.events == [] and records.rows["billing"]["names"] == []


async def test_of_two_origins_writing_one_new_key_at_once_the_second_is_refused(
    records: Records,
) -> None:
    """Both writes start together, and each owners read answers a turn later. The second
    waits for the lease the first holds through its insert, so its owners read sees the
    first's row: it is refused and named, and asserts no alias for the key. Without the
    lease both reads would find the key free and both would write it."""
    first, second = await asyncio.gather(
        records.put([_record("billing")], origin="stream:directory"),
        records.put([_record("billing", aliases=["entity:service/pay"])]),
    )
    assert (first.written, second.written) == (1, 0)
    assert second.refused_foreign_origin == ("billing",)
    assert records.rows["billing"]["origin"] == "stream:directory"
    assert [e[0] for e in records.events] == [
        *("lease", "owners", "aliases", "insert", "released"),
        *("lease", "owners", "released"),
    ]
    assert [owned for kind, owned in records.writes() if kind == "aliases"] == [
        {"entity:service/billing": []}
    ]


async def test_a_write_past_the_row_limit_is_refused(
    records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "PUT_ROWS_MAX", 1)
    with pytest.raises(ValidationError) as refused:
        await records.put([_record("billing"), _record("search")])
    assert refused.value.extra["reason"] == "limit"


async def test_new_records_are_written_with_their_aliases_first(records: Records) -> None:
    out = await records.put(
        [
            _record(
                "billing", aliases=["entity:service/payments"], match_values={"ticket": ["BILL"]}
            ),
            _record("search"),
        ]
    )
    assert (out.written, out.unchanged, out.refused) == (2, 0, {})
    (kind, owned), insert = records.writes()
    assert kind == "aliases" and insert == ("insert", ["billing", "search"])
    assert records.sources == [ORIGIN] and records.ensured == 1
    assert owned["entity:service/billing"] == [
        AliasAssertion(
            "entity:service/payments", "entity:service/billing", AliasReason.EXTERNAL_KEY
        ),
        AliasAssertion("entity:service/BILL", "entity:service/billing", AliasReason.LOOKUP_FORM),
    ]
    assert owned["entity:service/search"] == []
    row = records.rows["billing"]
    assert (row["origin"], row["actor"], row["source_class"]) == (ORIGIN, ACTOR, "external")
    assert row["first_seen"] == row["last_seen"]


async def test_an_unchanged_record_is_left_and_a_changed_one_keeps_its_first_sighting(
    records: Records,
) -> None:
    await records.put([_record("billing", names=["Billing"])])
    first = dict(records.rows["billing"])
    records.events.clear()
    out = await records.put([_record("billing", names=["Billing"])])
    assert (out.written, out.unchanged) == (0, 1) and records.writes() == []
    out = await records.put([_record("billing", names=["Billing v2"])])
    assert out.written == 1
    row = records.rows["billing"]
    assert row["first_seen"] == first["first_seen"]
    assert row["version"] > first["version"] and row["digest"] != first["digest"]


async def test_a_key_another_origin_owns_live_is_refused_and_a_retired_one_taken_over(
    records: Records,
) -> None:
    await records.put([_record("billing"), _record("search")], origin="stream:directory")
    records.rows["search"] = records.rows["search"] | {"state": "retired"}
    out = await records.put([_record("search"), _record("billing")])
    assert out.refused_foreign_origin == ("billing",)
    assert (out.refused, out.refused_rows) == ({"foreign_origin": 1}, (1,))
    assert out.written == 1 and records.rows["search"]["origin"] == ORIGIN
    assert records.rows["billing"]["origin"] == "stream:directory"


async def test_a_key_given_twice_in_one_write_is_counted_once(records: Records) -> None:
    out = await records.put([_record("billing"), _record("billing", names=["Other"])])
    assert out.written == 1 and out.refused == {"duplicate_key": 1}
    assert out.refused_rows == (1,)
    assert records.rows["billing"]["names"] == []


@pytest.mark.parametrize(
    ("kind", "spec", "fields"),
    [
        pytest.param("service", {"key_pattern": ".+"}, {"key": "Billing"}, id="key-off-pattern"),
        pytest.param(
            "service",
            {"identity_attributes": ["tier", "owner"]},
            {"attributes": {"owner": "payments"}},
            id="undeclared-attribute",
        ),
        pytest.param(
            "service",
            {"match_keys": [{"name": "ticket"}, {"name": "repo"}]},
            {"match_values": {"repo": ["billing-svc"]}},
            id="undeclared-match-key",
        ),
        pytest.param(
            "service",
            {"match_keys": [{"name": "ticket", "contact": True}], "person": True},
            {"match_values": {"ticket": ["ada@example.com"]}},
            id="person-key-with-no-contact-key",
        ),
        pytest.param("host", {}, {"aliases": ["entity:host/pay"]}, id="alias-of-another-kind"),
        pytest.param(
            "host", {}, {"match_values": {"ticket": ["BILL"]}}, id="lookup-of-another-kind"
        ),
    ],
)
async def test_a_record_the_stored_spec_does_not_take_is_refused(
    records: Records, kind: str, spec: dict[str, Any], fields: dict[str, Any]
) -> None:
    """A record built from a spec the kind no longer has, or for another kind, is
    counted and never written: the write checks each record against the spec it read."""
    built = EntitySpec.model_validate(SERVICE.model_dump() | spec)
    stale = ek.record_input("acme", kind, built, **({"key": "billing"} | fields))
    out = await records.put([stale, _record("search")])
    assert (out.written, out.refused) == (1, {"spec_mismatch": 1})
    assert set(records.rows) == {"search"}
    assert [owned for what, owned in records.writes() if what == "aliases"] == [
        {"entity:service/search": []}
    ]


async def test_a_record_holding_a_contact_in_clear_is_refused_whatever_built_it(
    records: Records,
) -> None:
    """A record built by hand, past `record_input`'s checks, still meets the contact rule
    at the writer: a contact name and a match value in clear are never written."""
    smuggled = ek.RecordInput(
        key="billing", names=("ada@example.com",), match_keys=("ticket:ada@example.com",)
    )
    out = await records.put([smuggled, _record("search")])
    assert (out.written, out.refused) == (1, {"spec_mismatch": 1})
    assert set(records.rows) == {"search"}
    assert "example.com" not in repr(records.events)


async def test_a_large_write_asserts_and_inserts_chunk_by_chunk(
    records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "CHUNK_RECORDS", 2)
    await records.put([_record(k) for k in ("aa", "bb", "cc")])
    assert [kind for kind, _ in records.writes()] == ["aliases", "insert", "aliases", "insert"]


async def test_values_holding_a_contact_are_dropped_and_counted(records: Records) -> None:
    out = await records.put(
        [_record("billing", names=["ops@example.com"], match_values={"ticket": ["a@example.com"]})]
    )
    assert out.dropped == {"contact": 2}
    assert "example.com" not in repr(records.rows["billing"])
