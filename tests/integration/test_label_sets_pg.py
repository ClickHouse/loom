"""A labelled write's label state under the Postgres memory authority
(`server.memory.store.label_sets_pg`): `labels.record_write` stores the set under the
target's shadow and each removal entry once, the loader reads the set back, an id past the
signed range included, and an entry a count cleared is made live again by the next write
that relies on it. A citation's read by id finds the live sets of its ids with their item
sets, unsigned, and its read of the cited heads finds each live labelled head of a cited
key once, within its bound of rows. The kept count finds the live sets that hold a
person's kept entry and counts the live heads stored under them. A user erasure
(`server/erasure/store/steps_pg.py`) takes the label sets that hold a person entry of the
user, plain (`user:<p>`) or in a bot's form (`user:<p>/<bot>`), in any case and under any
of the user's spellings, with the run reads of such an entry; a rerun's count of what was
written since finds the same sets, the census counts none of them left, and the sets of
another person or of namespaces alone stay. Whether an org holds any set, removed ones
included, is read from the same table and from the org's generation of sets, which
outlives the sets a user erasure takes. The first boot's copies (`label_state_boot`) store
each set ClickHouse holds as it is, whatever its entry count, and each removal entry, a
cleared one with its estimate; a second copy keeps each row already stored. Runs in a
database of its own; needs LOOM_PG_DSN, and LOOM_CH_HOST for the namespace label state a
write reads."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server import boot
from server.auth import namespace_labels
from server.auth.namespace_labels import ShadowSet
from server.core import boot_copies, grant_cache, label_scope, mode_steps, pg, set_ids
from server.erasure.domain.scopes import unfinished
from server.erasure.store import steps_pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import label_state_boot, labels, run_reads
from server.memory.domain.labels import Claims, LabelSet, principal_of
from server.memory.store import declassify, label_sets_pg, pg_memory, reads, run_reads_pg
from server.settings import settings
from tests.integration import _in_process
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


def _forget() -> None:
    """What this process knows it stored: a later write reads the stores again."""
    labels._known_sets.clear()
    labels._known_removals.clear()


@contextlib.asynccontextmanager
async def _own_postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The Postgres authority on a database of the test's own, and an admin connection to
    it."""
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


@contextlib.asynccontextmanager
async def _authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """`_own_postgres` with the stores a labelled write reads, and nothing known stored."""
    async with _own_postgres(monkeypatch) as admin:
        _forget()
        try:
            async with _in_process.stores():
                yield admin
        finally:
            _forget()


async def test_a_labelled_write_stores_its_set_and_removal_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet(("r1#0", "r2#0"), ("e1#0:everyone",), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        sets = await admin.fetch(
            "SELECT namespace, label_set_id, input_namespaces, removed FROM loom.label_sets"
            " WHERE org = $1",
            org,
        )
        assert [
            (r["namespace"], set_ids.u64(r["label_set_id"]), list(r["input_namespaces"]))
            for r in sets
        ] == [("c~derived", label.label_set_id, ["r1#0", "r2#0"])]
        assert [r["removed"] for r in sets] == [False]
        removals = await admin.fetch(
            "SELECT namespace, removed_namespace, incarnation, rule, cleared"
            " FROM loom.label_removals WHERE org = $1",
            org,
        )
        assert [tuple(r) for r in removals] == [("c", "e1", 0, "everyone", False)]

        _forget()
        await labels.record_write(org, "c", label, actor="sa:x")  # the summary holds it live
        assert await admin.fetchval("SELECT count(*) FROM loom.label_sets WHERE org = $1", org) == 1
        count = "SELECT count(*) FROM loom.label_removals WHERE org = $1"
        assert await admin.fetchval(count, org) == 1
        loaded = await namespace_labels.shadow_sets(org, ["c~derived"])
        assert loaded["c~derived"].sets == (ShadowSet(label.label_set_id, ("r1#0", "r2#0")),)


async def test_the_live_label_sets_of_ids_read_back_unsigned_with_their_item_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read by id of a citation's sets (`namespace_labels.live_sets_by_id`): each live
    set of an asked id in the shadow reads back with its entries, its item set and its item
    count, ids past the signed range unsigned; a removed set, another shadow's, another
    org's and an id no set holds do not."""
    big = 2**63 + 5
    async with _own_postgres(monkeypatch) as admin:
        org, other = unique_org("label-pg"), unique_org("label-pg")
        stored = [
            (org, "c~derived", 7, ["r1#0"], big, 3, False),
            (org, "c~derived", big, ["r2#0"], 0, 0, False),
            (org, "c~derived", 8, ["r3#0"], 0, 0, True),
            (org, "d~derived", 9, ["r1#0"], 0, 0, False),
            (other, "c~derived", 10, ["r1#0"], 0, 0, False),
        ]
        await admin.executemany(
            "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces,"
            " item_set_id, item_count, removed) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            [
                (o, ns, set_ids.pg_int64(i), entries, set_ids.pg_int64(items), count, removed)
                for o, ns, i, entries, items, count, removed in stored
            ],
        )
        found = await namespace_labels.live_sets_by_id(org, "c~derived", [big, 11, 10, 9, 8, 7])
        assert found == (ShadowSet(7, ("r1#0",), big, 3), ShadowSet(big, ("r2#0",)))


async def test_the_cited_heads_read_back_once_each_with_their_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a citation's heads (`reads.label_rows_by_keys` from
    `pg_memory.cited_label_rows`): each live head of a cited key in the shadow that carries a
    label set reads back with its version, its set id unsigned past the signed range and its
    entries as lists, under any identity, and heads of two identities with the same columns
    read back once. A tombstoned head, a head of no label set, another shadow's, another
    org's and an uncited key's do not. One head past the bound raises; the bound itself
    reads every head."""
    big = 2**64 - 1
    now = datetime.now(UTC).isoformat(sep=" ")
    async with _own_postgres(monkeypatch):
        org, other = unique_org("label-pg"), unique_org("label-pg")

        def head(label_set_id: int, *entries: str, removed: str = "", gone: bool = False) -> Any:
            return {
                "label_set_id": label_set_id,
                "input_namespaces": list(entries),
                "reach_removed": [removed] if removed else [],
                "tombstoned_at": now if gone else None,
            }

        stored = [
            (org, "c~derived", "a", "k", 3, head(big, "r1#0", removed="x#0:everyone")),
            (org, "c~derived", "b", "k", 3, head(big, "r1#0", removed="x#0:everyone")),
            (org, "c~derived", "c", "k", 2, head(7, "r2#0")),
            (org, "c~derived", "a", "gone", 4, head(7, "r2#0", gone=True)),
            (org, "c~derived", "a", "plain", 1, head(0)),
            (org, "c~derived", "a", "uncited", 1, head(7, "r2#0")),
            (org, "d~derived", "a", "k", 1, head(7, "r2#0")),
            (other, "c~derived", "a", "k", 1, head(7, "r2#0")),
        ]
        for o, ns, agent, key, version, row in stored:
            await pg.execute(
                "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id,"
                " memory_key, memory_id, version, seq, content_sha256, row)"
                " VALUES ($1, $2, $3, '-', '-', $4, $5, $6, 1, '', $7)",
                o,
                ns,
                agent,
                key,
                uuid.uuid4(),
                version,
                row,
            )

        async def cited() -> list[dict[str, Any]]:
            keys = ["k", "gone", "plain"]
            found = await reads.label_rows_by_keys(org, "c~derived", keys, scope=WHOLE_NAMESPACE)
            return sorted(found, key=lambda r: r["version"])

        expected = [
            {
                "namespace": "c~derived",
                "memory_key": "k",
                "version": 2,
                "label_set_id": 7,
                "input_namespaces": ["r2#0"],
                "reach_removed": [],
            },
            {
                "namespace": "c~derived",
                "memory_key": "k",
                "version": 3,
                "label_set_id": big,
                "input_namespaces": ["r1#0"],
                "reach_removed": ["x#0:everyone"],
            },
        ]
        assert await cited() == expected
        monkeypatch.setattr(reads, "_CITED_ROWS_MAX", 2)
        assert await cited() == expected
        monkeypatch.setattr(reads, "_CITED_ROWS_MAX", 1)
        with pytest.raises(RuntimeError, match="more than 1 heads"):
            await cited()


async def test_an_org_holds_a_label_set_once_a_labelled_write_stored_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check a keyed call's refusal row reads per org (`namespace_labels._load_any_set`)
    reads Postgres under its authority: an org holds no set until a labelled write stores
    one, holds it once removed, and still counts once a user erasure took its last set, as
    the write moved the org's generation of sets; another org's set is not its own."""
    async with _authority(monkeypatch) as admin:
        org, other = unique_org("label-pg"), unique_org("label-pg")
        assert await namespace_labels._load_any_set(org) is False
        await labels.record_write(org, "c", LabelSet(("r1#0",), (), "bot", "agent"), actor="sa:x")
        assert await namespace_labels._load_any_set(org) is True
        await admin.execute("UPDATE loom.label_sets SET removed = true WHERE org = $1", org)
        assert await namespace_labels._load_any_set(org) is True
        await admin.execute("DELETE FROM loom.label_sets WHERE org = $1", org)
        assert await namespace_labels._load_any_set(org) is True
        assert await namespace_labels._load_any_set(other) is False


async def test_a_set_id_past_the_signed_range_reads_back_unsigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = next((f"r{i}#0",) for i in range(256) if set_ids.set_id((f"r{i}#0",)) >= 2**63)
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet(entries, (), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        stored = await admin.fetchval(
            "SELECT label_set_id FROM loom.label_sets WHERE org = $1", org
        )
        assert stored < 0 and set_ids.u64(stored) == label.label_set_id
        loaded = await namespace_labels.shadow_sets(org, ["c~derived"])
        assert loaded["c~derived"].sets == (ShadowSet(label.label_set_id, entries),)


async def _kept_head(
    admin: Any,
    org: str,
    shadow: str,
    key: str,
    label_set_id: int,
    *,
    gone: bool,
    removed: list[str] | None = None,
    status: str = "active",
) -> None:
    """A head of `shadow` stored under `label_set_id` at `status`, tombstoned when `gone`,
    carrying the removal entries `removed`."""
    memory_id = uuid.uuid4()
    row = {
        "org": org,
        "namespace": shadow,
        "agent": "a",
        "user_id": "p1",
        "session_id": "-",
        "memory_key": key,
        "memory_id": memory_id,
        "value": "v",
        "version": 1,
        "label_set_id": label_set_id,
        "reach_removed": removed or [],
        "content_sha256": "c" * 64,
        "tombstoned_at": datetime(2026, 1, 2, tzinfo=UTC) if gone else None,
        "status": status,
    }
    await admin.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, 'a', 'p1', '-', $3, $4, 1, 1, $5, $6::jsonb)",
        org,
        shadow,
        key,
        memory_id,
        row["content_sha256"],
        json.dumps(pg_memory.sparse_row(pg_memory.encode_row(row))),
    )


async def test_the_kept_count_finds_the_persons_sets_and_counts_their_live_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept count's statements under the Postgres authority: a live set of any shadow
    whose entries hold the person's kept entry, its id past the signed range read back
    unsigned (`namespace_labels.kept_sets`), and the live heads under those sets, counted
    per shadow and stopping at the cap (`reads.set_row_counts`). A removed set, another
    person's, a tombstoned head, a superseded, duplicate or proposed one, a head under
    another set and one that carries a removal entry the request does not hold count none."""
    mine, theirs = label_scope.kept_entry("p1"), label_scope.kept_entry("p2")
    big = 2**63 + 5
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        for shadow, set_id, entries in (
            ("c~derived", 11, ["r1#0", mine]),
            ("d~derived", big, [mine]),
            ("d~derived", 12, [theirs]),
            ("d~derived", 13, [mine]),
        ):
            await label_sets_pg.insert_set(org, shadow, set_id, entries, actor="sa:x")
        await admin.execute(
            "UPDATE loom.label_sets SET removed = true WHERE org = $1 AND label_set_id = 13", org
        )
        assert await namespace_labels.kept_sets(org, "p1") == {
            "c~derived": frozenset({11}),
            "d~derived": frozenset({big}),
        }

        for shadow, key, set_id, gone in (
            ("c~derived", "k1", 11, False),
            ("c~derived", "k2", 11, False),
            ("c~derived", "k3", 11, True),
            ("c~derived", "k4", 12, False),
            ("d~derived", "k5", big, False),
            ("d~derived", "k6", 11, False),
        ):
            await _kept_head(admin, org, shadow, key, set_id, gone=gone)
        for key, status in (("k8", "superseded"), ("k9", "duplicate"), ("k10", "proposed")):
            await _kept_head(admin, org, "c~derived", key, 11, gone=False, status=status)
        sets = {"c~derived": {11}, "d~derived": {big}}
        every = label_scope.LabelScope(targets=("c", "d"))

        async def count(label: label_scope.LabelScope, cap: int = 100) -> dict[str, int]:
            return await reads.set_row_counts(org, sets, label=label, cap=cap)

        assert await count(every) == {"c~derived": 2, "d~derived": 1}
        assert sum((await count(every, cap=2)).values()) == 2
        lapsed = label_scope.LabelScope(targets=("c", "d"), unheld={"c": ("r1#0:everyone",)})
        await _kept_head(admin, org, "c~derived", "k7", 11, gone=False, removed=["r1#0:everyone"])
        assert await count(every) == {"c~derived": 3, "d~derived": 1}
        assert await count(lapsed) == {"c~derived": 2, "d~derived": 1}


async def test_an_entry_a_count_cleared_is_live_again_after_the_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet((), ("e1#0:everyone",), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        # A count that clears an entry moves the summary's watermark.
        await admin.execute("UPDATE loom.label_removals SET cleared = true WHERE org = $1", org)
        await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
        assert await namespace_labels.live_removals(org, "c") == frozenset()

        await labels.record_write(org, "c", label, actor="sa:x")
        cleared = "SELECT cleared FROM loom.label_removals WHERE org = $1"
        assert await admin.fetchval(cleared, org) is False
        live = await namespace_labels.live_removals(org, "c")
        assert live == frozenset({("e1", 0, "everyone")})


# The spellings the directory ties to P1, lower-cased (`saga_steps.folded_spellings`).
SPELLINGS = ["p1", "p1@example.com"]


async def _residue(org: str) -> tuple[int, int]:
    """The label sets and run reads a census of P1's erasure counts."""
    held = await steps_pg.pg_residue(org, "user_id", "P1", spellings=SPELLINGS)
    return held["pg:loom.label_sets"], held[f"pg:{steps_pg._RUN_READS}"]


async def test_a_user_erasure_takes_each_form_of_the_persons_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        before = datetime.now(UTC) - timedelta(seconds=1)
        for set_id, entries in (
            (1, ["user:p1"]),
            (2, ["r1#0", "user:P1/sa:x"]),
            (3, ["user:p10/sa:x"]),
            (4, ["r1#0"]),
            # Declared under P1's address.
            (5, ["user:p1@example.com/sa:x"]),
            # Written by an older build from a run this build recorded, which appends `#0`.
            (6, ["user:P1#0"]),
            (7, ["r1#0", "user:p1/sa:x#0"]),
        ):
            await label_sets_pg.insert_set(org, "c~derived", set_id, entries, actor="sa:x")
        ident = run_reads.Ident(actor="sa:x")
        # A bot's read of a row labelled for P1 names P1 among its subjects.
        await run_reads_pg.insert(
            [
                run_reads._row(org, "run:x0", "read", "user:p1/sa:x", 0, "user:p1", BOT, ident),
                run_reads._row(org, "run:x1", "read", "r1", 0, "", BOT, ident),
            ]
        )
        assert await _residue(org) == (5, 1)
        # A rerun's count of what was written since finds what the step deletes.
        step = {"pg_label_state.delete"}
        written = await steps_pg.pg_written_after(
            org, "user_id", "P1", before, step, spellings=SPELLINGS
        )
        assert written == 5
        assert await steps_pg.delete_pg_label_sets_by_user(org, "P1", SPELLINGS) == 5
        await steps_pg.delete_pg_run_reads_by_user(org, "P1", SPELLINGS)
        assert await _residue(org) == (0, 0)
        kept = (
            "SELECT array_agg(label_set_id ORDER BY label_set_id) FROM loom.label_sets"
            " WHERE org = $1"
        )
        assert await admin.fetchval(kept, org) == [3, 4]
        runs = "SELECT array_agg(run_key) FROM loom.run_reads WHERE org = $1"
        assert await admin.fetchval(runs, org) == ["run:x1"]


async def test_a_user_erasure_leaves_a_writer_identitys_kept_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user spelled like a writer identity (`bot:<family>`) loses its plain entry, never
    the kept entry of that writer identity, which a person's kept entry would match."""
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        for set_id, entries in (
            (1, ["user:bot:sa:b"]),
            (2, ["r1#0", "user:bot:sa:b#kept"]),
            (3, ["user:p1#kept"]),
        ):
            await label_sets_pg.insert_set(org, "c~derived", set_id, entries, actor="sa:x")
        assert await steps_pg.delete_pg_label_sets_by_user(org, "Bot:SA:b", ["bot:sa:b"]) == 1
        assert await steps_pg.delete_pg_label_sets_by_user(org, "P1", SPELLINGS) == 1
        kept = (
            "SELECT array_agg(label_set_id ORDER BY label_set_id) FROM loom.label_sets"
            " WHERE org = $1"
        )
        assert await admin.fetchval(kept, org) == [2]


AT = datetime(2026, 1, 2, 3, 4, 5)  # a ClickHouse DateTime reads back naive, in UTC
PERSON = f"{label_scope.PERSON_ENTRY_PREFIX}alice"
# A person entry beyond ASCII, with a character outside the BMP: JSON text escapes both.
WIDE = f"{label_scope.PERSON_ENTRY_PREFIX}jos\u00e9\U00010348"


def _ch_set(namespace: str, *entries: str, **fields: Any) -> dict[str, Any]:
    """A loom.label_sets row as the copy's walk reads it from ClickHouse."""
    return {
        "org": "acme",
        "namespace": namespace,
        "label_set_id": set_ids.set_id(entries),
        "input_namespaces": list(entries),
        "first_at": AT,
        "actor": "bot",
        "removed": 0,
        "item_set_id": 0,
        "item_count": 0,
        **fields,
    }


ITEMS = 2**63 + 7  # an item set id past the signed range
# A page of one set of one entry, and a page of every shape a set takes: entry counts that
# differ, no entry, person entries, removed, an id past the signed range, an item set.
ONE_ENTRY = [_ch_set("c~derived", "r1#0")]
MIXED = [
    _ch_set("a~derived", "r1#0", "r2#0"),
    _ch_set("b~derived", "r3#0", removed=1, label_set_id=2**63 + 5),
    _ch_set("c~derived"),
    _ch_set("d~derived", "r1#0", PERSON, WIDE),
    _ch_set(
        "e~derived",
        "r1#0",
        label_set_id=label_scope.label_identity(("r1#0",), ITEMS),
        item_set_id=ITEMS,
        item_count=2,
    ),
]
# The rows of the item set the last set of MIXED carries, the retired marker among them.
ITEM_ROWS = [
    {"org": "acme", "item_set_id": ITEMS, "mirror": m, "source_uri": u, "first_at": AT}
    for m, u in (("", ""), ("acl-" + "a" * 24, "https://docs.example.com/a"))
]


class _ItemSets:
    """The ClickHouse reads of a boot copy: the item sets a page's label sets carry, from
    ITEM_ROWS, and the ones the disclosures name, none here."""

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        if sql == declassify._DISCLOSED_SETS_SQL:
            return []
        return [r for r in ITEM_ROWS if (r["org"], r["item_set_id"]) in params["sets"]]


def _ch_removal(namespace: str, **fields: Any) -> dict[str, Any]:
    """A loom.label_removals row as the copy's walk reads it from ClickHouse."""
    return {
        "org": "acme",
        "namespace": namespace,
        "removed_namespace": "code-a",
        "incarnation": 0,
        "rule": "org_readable",
        "est_rows": 7,
        "counted_at": AT,
        "cleared": 0,
        "actor": "bot",
        **fields,
    }


# A live entry, and a cleared one with its estimate at a large incarnation.
HELD_REMOVALS = [
    _ch_removal("c"),
    _ch_removal(
        "d", incarnation=1_700_000_000_000_000_000, rule="everyone", est_rows=40, cleared=1
    ),
]


async def _copy(
    monkeypatch: pytest.MonkeyPatch,
    held: list[dict[str, Any]],
    name: str = label_state_boot.SETS,
    table: str = "loom.label_sets",
) -> int:
    """Run the one-time step `name` as the boot registers it over one page holding `held`,
    given to its walk of `table` in place of a ClickHouse read; the rows it inserted."""

    async def walk(
        _ch: Any, walked: str, _key: Any, _columns: Any, after: Any
    ) -> tuple[list[dict[str, Any]], str | None]:
        assert walked == table
        return (held, json.dumps(["last"])) if after is None else ([], None)

    monkeypatch.setattr(boot_copies, "walk", walk)
    return await mode_steps.run_once(name, boot.MODE_STEPS[name](_ItemSets(), unfinished([])))


async def _stored(admin: Any) -> list[dict[str, Any]]:
    rows = await admin.fetch("SELECT * FROM loom.label_sets ORDER BY org, namespace")
    return [
        {
            **dict(r),
            "label_set_id": set_ids.u64(r["label_set_id"]),
            "input_namespaces": list(r["input_namespaces"]),
            "item_set_id": set_ids.u64(r["item_set_id"]),
        }
        for r in rows
    ]


def _as_copied(held: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**r, "first_at": AT.replace(tzinfo=UTC), "removed": bool(r["removed"])} for r in held]


@pytest.mark.parametrize("held", [ONE_ENTRY, MIXED], ids=["one-entry", "mixed"])
async def test_the_boot_copy_stores_each_set_as_clickhouse_holds_it(
    monkeypatch: pytest.MonkeyPatch, held: list[dict[str, Any]]
) -> None:
    """Each set reads back field by field as ClickHouse held it, with the rows of the item
    set it carries. A second copy of the same keys with other fields, as a rerun after a
    Postgres restore sends, inserts nothing and changes no stored set."""
    items = "SELECT org, item_set_id, mirror, source_uri, first_at FROM loom.label_item_sets"
    async with _own_postgres(monkeypatch) as admin:
        assert await _copy(monkeypatch, held) == len(held)
        assert await _stored(admin) == _as_copied(held)
        carried = [
            {**dict(r), "item_set_id": set_ids.u64(r["item_set_id"])}
            for r in await admin.fetch(items + " ORDER BY mirror")
        ]
        copied = [{**r, "first_at": AT.replace(tzinfo=UTC)} for r in ITEM_ROWS]
        assert carried == (copied if held is MIXED else [])

        changed = [{**r, "actor": "other", "removed": 1 - r["removed"]} for r in held]
        async with pg.migration_session() as conn:
            assert await label_sets_pg.copy_sets(conn, changed) == 0
        assert await _stored(admin) == _as_copied(held)


async def test_the_boot_copy_stores_each_removal_entry_as_clickhouse_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each entry reads back field by field, a cleared one with its estimate. A second copy
    of the same keys with other fields inserts nothing and changes no stored entry."""
    read = "SELECT * FROM loom.label_removals ORDER BY org, namespace"
    copied = [
        {**r, "counted_at": AT.replace(tzinfo=UTC), "cleared": bool(r["cleared"])}
        for r in HELD_REMOVALS
    ]
    async with _own_postgres(monkeypatch) as admin:
        inserted = await _copy(
            monkeypatch, HELD_REMOVALS, name=label_state_boot.REMOVALS, table="loom.label_removals"
        )
        assert inserted == 2
        assert [dict(r) for r in await admin.fetch(read)] == copied

        changed = [{**r, "est_rows": 1, "cleared": 1 - r["cleared"]} for r in HELD_REMOVALS]
        async with pg.migration_session() as conn:
            assert await label_sets_pg.copy_removals(conn, changed) == 0
        assert [dict(r) for r in await admin.fetch(read)] == copied
