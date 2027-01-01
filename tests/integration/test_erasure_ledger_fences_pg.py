"""Postgres's erasure ledger as the readers' fences read it under the Postgres authority
(`pg_ledger.unfinished_since`, `unfinished_reaching`, `open_namespace_erasures`), and as the
recovery worker lists the completed speaker erasures to judge (`completed_speaker_ids`): the rows
each returns, the index `erasure_ledger_unfinished` each statement reads among an org's
many completed rows, a running saga's row reopened after each abandonment and completed
whatever the recovery pass copies, a namespace erasure's plan kept whichever of the saga
and the recovery pass writes its row first, a user erasure's pin copied from ClickHouse's
ledger, and the sweep keeping an unfinished row as long as ClickHouse's ledger does. Each
test runs in a database of its own (`own_database`) and needs LOOM_PG_DSN; the pin's copy
also reads a migrated ClickHouse (LOOM_CH_HOST)."""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import pg_ledger
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG, NS = "o", "team"
_INSERT = (
    "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at, "
    "completed_at, abandoned_at) VALUES ($1, $2, $3, $4, $5, $6, $7)"
)
_LIST = json.dumps({"namespaces": [NS], "external": True})
_SESSION = json.dumps({"namespace": NS, "session_id": "s"})


@contextlib.asynccontextmanager
async def _ledger(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's Postgres pool on a migrated database of this test's own, and an admin
    connection to it."""
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


async def test_the_fences_read_the_open_rows_and_those_completed_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    since = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    since_s = int(since.timestamp()) + 60  # less the clock margin: `since`
    before, after = since - timedelta(days=1), since + timedelta(minutes=10)
    rows = {
        "open": (ORG, "namespace", NS, None, None),
        "other": (ORG, "namespace", "other", None, None),
        "done_before": (ORG, "namespace", NS, before, None),
        "done_after": (ORG, "namespace", NS, after, None),
        "abandoned": (ORG, "namespace", NS, None, before),
        "u1": (ORG, "user_id", "u1", None, None),
        "u2": (ORG, "user_id", "u2", None, None),
        "list": (ORG, "namespace_list", _LIST, None, None),
        "session": (ORG, "session", _SESSION, None, None),
        "other_org": ("p", "namespace", NS, None, None),
    }
    ids = {name: uuid.uuid4() for name in rows}
    async with _ledger(monkeypatch) as admin:
        for name, (org, scope_type, value, completed, abandoned) in rows.items():
            await admin.execute(
                _INSERT, org, ids[name], scope_type, value, before, completed, abandoned
            )
        named = {str(v): k for k, v in ids.items()}

        found = await pg_ledger.unfinished_since(ORG, since_s, 60)
        assert {named[r["erasure_id"]]: r["state"] for r in found} == {
            "open": "in_progress",
            "other": "in_progress",
            "done_after": "completed",
            "abandoned": "failed",
            "u1": "in_progress",
            "u2": "in_progress",
            "list": "in_progress",
        }
        assert all(
            (r["scope_type"], r["scope_value"]) == rows[named[r["erasure_id"]]][1:3] for r in found
        )
        assert len(await pg_ledger.unfinished_since(ORG, since_s, 60, limit=1)) == 1
        # A saga the recovery worker gave up on is left out only when asked.
        kept = await pg_ledger.unfinished_since(ORG, since_s, 60, skip_abandoned=True)
        assert sorted(named[r["erasure_id"]] for r in kept) == sorted(
            ["open", "other", "done_after", "u1", "u2", "list"]
        )

        async def reaching(user_id: str | None, *, skip_abandoned: bool) -> list[tuple[str, str]]:
            found = await pg_ledger.unfinished_reaching(
                ORG, NS, user_id, since_s, 60, skip_abandoned=skip_abandoned
            )
            return sorted((r["scope_type"], r["scope_value"]) for r in found)

        own, listed = ("namespace", NS), ("namespace_list", _LIST)
        u1, u2 = ("user_id", "u1"), ("user_id", "u2")
        # The open row, the one completed since and the abandoned one.
        assert await reaching(None, skip_abandoned=False) == sorted([own] * 3 + [listed, u1, u2])
        assert await reaching("u1", skip_abandoned=True) == sorted([own] * 2 + [listed, u1])
        assert await reaching("", skip_abandoned=True) == sorted([own] * 2 + [listed])

        open_scopes = await pg_ledger.open_namespace_erasures(ORG)
        assert sorted((r["scope_type"], r["scope_value"]) for r in open_scopes) == sorted(
            [own, ("namespace", "other"), listed]
        )


async def test_the_completed_speaker_erasures_listed_are_those_unmarked_within_the_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pg_ledger.completed_speaker_ids`: the speaker erasures of every org this ledger
    holds completed within the days asked whose items here hold no mark; one whose
    judgement only began is listed."""
    now = datetime.now(UTC).replace(microsecond=0)
    recent, old = now - timedelta(days=2), now - timedelta(days=40)
    done, old_done = recent + timedelta(hours=1), old + timedelta(hours=1)
    rows = {
        "unmarked": (ORG, "speaker", recent, done),
        "begun": (ORG, "speaker", recent, done),
        "marked": (ORG, "speaker", recent, done),
        "open": (ORG, "speaker", recent, None),
        "user": (ORG, "user_id", recent, done),
        "old": (ORG, "speaker", old, old_done),
        "other_org": ("p", "speaker", recent, done),
    }
    ids = {name: uuid.uuid4() for name in rows}
    items = {"begun": "attempt", "marked": ""}
    async with _ledger(monkeypatch) as admin:
        for name, (org, scope_type, requested, completed) in rows.items():
            await admin.execute(
                _INSERT, org, ids[name], scope_type, "{}", requested, completed, None
            )
        for name, key in items.items():
            await admin.execute(
                "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, "
                "value) VALUES ($1, $2, 'shadow_judged', '', $3, '')",
                ORG,
                ids[name],
                key,
            )
        named = {str(v): k for k, v in ids.items()}
        found = await pg_ledger.completed_speaker_ids(30, "shadow_judged")
        assert sorted(named[i] for i in found) == ["begun", "other_org", "unmarked"]


def _index_names(plan: dict[str, Any]) -> set[str]:
    names = {plan["Index Name"]} if "Index Name" in plan else set()
    for child in plan.get("Plans", []):
        names |= _index_names(child)
    return names


async def test_each_fence_reads_the_unfinished_index_among_many_completed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    since = datetime.now(UTC) - timedelta(hours=1)
    since_s = int(since.timestamp())
    async with _ledger(monkeypatch) as admin:
        assert await admin.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'loom' "
            "AND indexname = 'erasure_ledger_unfinished'"
        ) == (
            "CREATE INDEX erasure_ledger_unfinished ON loom.erasure_ledger "
            "USING btree (org, completed_at)"
        )
        # Two months of an org's completed erasures, a few open ones, and another org's.
        for org in (ORG, "p"):
            await admin.execute(
                "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, "
                "requested_at, completed_at) SELECT $1, gen_random_uuid(), 'user_id', 'u' || g, "
                "now() - interval '60 days', now() - interval '1 day' - g * interval '1 minute' "
                "FROM generate_series(1, 5000) g",
                org,
            )
        for scope_type, value in (("namespace", NS), ("user_id", "u1"), ("namespace_list", _LIST)):
            await admin.execute(_INSERT, ORG, uuid.uuid4(), scope_type, value, since, None, None)
        await admin.execute("ANALYZE loom.erasure_ledger")

        plans: list[set[str]] = []
        real = pg.fetch

        async def fetch(sql: str, *args: Any) -> list[Any]:
            raw = await admin.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args)
            plans.append(_index_names(json.loads(raw)[0]["Plan"]))
            return await real(sql, *args)

        monkeypatch.setattr(pg, "fetch", fetch)
        assert len(await pg_ledger.unfinished_since(ORG, since_s, 0)) == 3
        assert len(await pg_ledger.unfinished_since(ORG, since_s, 0, limit=1)) == 1
        assert len(await pg_ledger.unfinished_reaching(ORG, NS, None, since_s, 0)) == 3
        assert len(await pg_ledger.open_namespace_erasures(ORG)) == 2
        assert plans == [{"erasure_ledger_unfinished"}] * 4


class _ClickHouse:
    """ClickHouse's ledger as `backfill` reads it, in this ledger's shape: `rows`, which a
    test changes between passes."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "id IN" in sql:  # the open-row check: the terminal rows among `ids`
            wanted = {str(i) for i in params["ids"]}
            return [
                r
                for r in self.rows
                if str(r["id"]) in wanted and (r["completed_at"] or r["abandoned_at"])
            ]
        return self.rows[: params["limit"]]


def _request(requested: datetime) -> dict[str, Any]:
    return {
        "org": ORG,
        "id": uuid.uuid4(),
        "scope_type": "namespace",
        "scope_value": NS,
        "purge": True,
        "requester": "ops",
        "urgency": "normal",
        "requested_at": requested,
        "mirror_marked": False,
        "detail": "",
    }


def _ch_row(
    row: dict[str, Any], *, completed: datetime | None = None, abandoned: datetime | None = None
) -> dict[str, Any]:
    return {**row, "completed_at": completed, "abandoned_at": abandoned}


async def test_a_running_saga_reopens_each_abandonment_and_its_completion_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    row = _request(requested)
    erasure_id = str(row["id"])
    stored = {
        **row,
        "pg_steps": [],
        "shared_erased": "{}",
        "key_generation": None,
        "answer_key_seq": None,
        "person_hashes": None,
        "completed_at": None,
        "abandoned_at": None,
    }
    abandoned_at = requested + timedelta(minutes=5)
    completed_at = requested + timedelta(minutes=9)
    sql = "SELECT * FROM loom.erasure_ledger WHERE org = $1 AND id = $2"
    ch = _ClickHouse()
    monkeypatch.setattr(pg_ledger, "_cursor", None)

    async def fenced() -> bool:
        since_s = int(requested.timestamp())
        reaching = await pg_ledger.unfinished_reaching(ORG, NS, "", since_s, 0, skip_abandoned=True)
        scopes = [{"scope_type": "namespace", "scope_value": NS}] if reaching else []
        assert await pg_ledger.open_namespace_erasures(ORG) == scopes
        assert reaching == [{"erasure_id": erasure_id, **scope} for scope in scopes]
        return bool(reaching)

    async with _ledger(monkeypatch) as admin:
        await pg_ledger.record(row)
        await pg_ledger.abandon(ORG, erasure_id, abandoned_at)
        ch.rows = [_ch_row(row, abandoned=abandoned_at)]
        await pg_ledger.backfill(100, ch=ch)  # type: ignore[arg-type]
        assert dict(await admin.fetchrow(sql, ORG, row["id"])) == {
            **stored,
            "abandoned_at": abandoned_at,
        }
        assert not await fenced()

        # `loom erasure-re-verify --resume` runs it again: ClickHouse's `in_progress`
        # checkpoint, then the reopen (`saga._checkpoint_running`); a recovery pass then
        # finds nothing to copy back.
        ch.rows = [_ch_row(row)]
        await pg_ledger.reopen(ORG, erasure_id)
        await pg_ledger.backfill(100, ch=ch)  # type: ignore[arg-type]
        assert dict(await admin.fetchrow(sql, ORG, row["id"])) == stored
        assert await fenced()

        # A step outlasts the recovery pass's stale threshold, which abandons the saga
        # while it runs (or copies back an abandonment it read before the checkpoint): the
        # fences miss the run until the step's own checkpoint reopens the row.
        await pg_ledger.abandon(ORG, erasure_id, abandoned_at)
        assert not await fenced()
        await pg_ledger.reopen(ORG, erasure_id)
        assert await fenced()

        # One lands between the last step's checkpoint and the completion, which replaces it.
        await pg_ledger._upsert([_ch_row(row, abandoned=abandoned_at)])
        await pg_ledger.complete(ORG, erasure_id, completed_at)
        await pg_ledger.reopen(ORG, erasure_id)  # a completed row stays completed
        await pg_ledger.record(row)
        done = {**stored, "completed_at": completed_at}
        assert dict(await admin.fetchrow(sql, ORG, row["id"])) == done
        assert [r["id"] for r in await pg_ledger.completed_since(requested)] == [row["id"]]

        # A completion the saga could not record over an abandonment: the next pass copies
        # ClickHouse's.
        other = _request(requested + timedelta(seconds=1))
        await pg_ledger.record(other)
        await pg_ledger.abandon(ORG, str(other["id"]), abandoned_at)
        ch.rows = [_ch_row(row, completed=completed_at), _ch_row(other, completed=completed_at)]
        await pg_ledger.backfill(100, ch=ch)  # type: ignore[arg-type]
        assert dict(await admin.fetchrow(sql, ORG, other["id"])) == {
            **stored,
            **other,
            "completed_at": completed_at,
        }
        assert dict(await admin.fetchrow(sql, ORG, row["id"])) == done


async def test_a_row_copied_before_its_saga_recorded_it_keeps_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recovery pass copies a namespace erasure's plan with ClickHouse's row, a record
    fills a row copied with none, and neither replaces a stored plan: a replay after a
    ClickHouse restore runs `label_reached.erase` by the plan its saga registered."""
    requested = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    plan = json.dumps({"label_reach": "org"})
    copied, bare = _request(requested), _request(requested + timedelta(seconds=1))
    sql = "SELECT detail FROM loom.erasure_ledger WHERE org = $1 AND id = $2"
    ch = _ClickHouse()
    monkeypatch.setattr(pg_ledger, "_cursor", None)
    async with _ledger(monkeypatch) as admin:
        # ClickHouse's row is copied in before the saga records it.
        ch.rows = [_ch_row({**copied, "detail": plan})]
        await pg_ledger.backfill(100, ch=ch)  # type: ignore[arg-type]
        await pg_ledger.record({**copied, "detail": plan})
        assert await admin.fetchval(sql, ORG, copied["id"]) == plan
        # A row copied with none, as a build that copied no detail left it.
        await admin.execute(_INSERT, ORG, bare["id"], "namespace", NS, requested, None, None)
        await pg_ledger.record({**bare, "detail": plan})
        assert await admin.fetchval(sql, ORG, bare["id"]) == plan
        ch.rows = [_ch_row({**bare, "detail": json.dumps({"label_reach": {}})})]
        await pg_ledger.backfill(100, ch=ch)  # type: ignore[arg-type]
        assert await admin.fetchval(sql, ORG, bare["id"]) == plan


async def test_a_user_erasure_only_clickhouse_records_is_copied_with_its_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recovery pass copies the person hashes a user saga pinned in ClickHouse's ledger
    row into `person_hashes`, an empty pin as an empty one, and fills a row that has none,
    but keeps the first pin a row has: a replay after a ClickHouse restore keys the user's
    entity rows by them once the directory no longer ties the user's emails. A row with no
    pin stays NULL. A record carries a pin as the copy does, into a new row and into a
    stored one that has none. Writes ClickHouse's rows as the saga checkpoints them."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        await _copy_pins(monkeypatch, ch)
    finally:
        await ch.disconnect()


async def _copy_pins(monkeypatch: pytest.MonkeyPatch, ch: Any) -> None:
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.saga import checkpoint, request_row_template
    from server.erasure.domain.receipts import pin_detail

    org = unique_org("pin-copy")
    requested = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    completed = requested + timedelta(minutes=1)
    # Each request ClickHouse's ledger records: its scope type and the pin its `detail` holds.
    pins: dict[str, tuple[str, list[str] | None]] = {
        "pinned": ("user_id", ["h1", "h2"]),
        "empty": ("user_id", []),
        "bare": ("user_id", None),
        "kept": ("user_id", ["h1"]),
        "filled": ("user_id", ["h3"]),
        "repaired": ("user_id", ["h6"]),
        "planned": ("namespace", ["h7"]),
    }
    rows = {}
    for n, (name, (scope_type, hashes)) in enumerate(pins.items()):
        rows[name] = request_row_template(
            erasure_id=str(uuid.uuid4()),
            input=ErasureRequestInput(
                org=org, scope_type=scope_type, scope_value=name, requester="ops"
            ),
            actor="human:admin",
            requested_at=requested + timedelta(seconds=n),
            attempts=1,
            reference="",
            detail=pin_detail(hashes),
        )
        await checkpoint(
            row=rows[name],
            status="completed",
            steps_completed=["entity.erase_person"],
            current_step=1,
            completed_at=completed,
        )

    def written(name: str, pin: list[str] | None, done: datetime | None) -> dict[str, Any]:
        """The columns this ledger writes of request `name`'s row."""
        return {
            "org": org,
            "id": uuid.UUID(str(rows[name]["id"])),
            "scope_type": rows[name]["scope_type"],
            "scope_value": rows[name]["scope_value"],
            "purge": True,
            "requester": "ops",
            "urgency": "normal",
            "requested_at": rows[name]["requested_at"].replace(tzinfo=UTC),
            "completed_at": done and done.replace(tzinfo=UTC),
            "abandoned_at": None,
            "mirror_marked": False,
            "detail": "",
            "person_hashes": pin,
        }

    async with _ledger(monkeypatch) as admin:

        async def stored() -> dict[str, dict[str, Any]]:
            found = await admin.fetch(
                "SELECT org, id, scope_type, scope_value, purge, requester, urgency, "
                "requested_at, completed_at, abandoned_at, mirror_marked, detail, person_hashes "
                "FROM loom.erasure_ledger WHERE org = $1",
                org,
            )
            return {str(r["id"]): dict(r) for r in found}

        # Two rows registered as the saga begins, before its pin: one pinned here first.
        await pg_ledger.record({**rows["kept"], "detail": ""})
        await pg_ledger.pin_person_hashes(org, str(rows["kept"]["id"]), ["h0"])
        await pg_ledger.record({**rows["filled"], "detail": ""})
        # One completed here with no pin, as a copy by a build that copied none left it.
        await pg_ledger.record({**rows["repaired"], "detail": ""})
        await pg_ledger.complete(org, str(rows["repaired"]["id"]), completed)
        # The walk from just before these rows, past other tests' older ones.
        zero = "00000000-0000-0000-0000-000000000000"
        monkeypatch.setattr(pg_ledger, "_cursor", (requested - timedelta(seconds=1), zero))
        await pg_ledger.backfill(1000, ch=ch)
        copied = await stored()
        # A replay after a Postgres restore records the row ClickHouse's ledger holds, which
        # pins: into a stored row with no pin, and into a new one.
        await pg_ledger.record({**rows["bare"], "detail": pin_detail(["h5"])})
        rows["new"] = {**rows["bare"], "id": str(uuid.uuid4()), "detail": pin_detail(["h4"])}
        await pg_ledger.record(rows["new"])
        recorded = await stored()
    expected = {n: pin for n, (_scope, pin) in pins.items()}
    # The first pin is kept; another scope's `detail` pins nothing, and a namespace erasure
    # keeps its `detail` whole.
    expected.update(kept=["h0"], planned=None)
    want = {str(rows[n]["id"]): written(n, pin, completed) for n, pin in expected.items()}
    want[str(rows["planned"]["id"])]["detail"] = pin_detail(["h7"])
    assert copied == want
    assert recorded == {
        **copied,
        str(rows["bare"]["id"]): written("bare", ["h5"], completed),
        rows["new"]["id"]: written("new", ["h4"], None),
    }


async def test_the_sweep_keeps_an_unfinished_row_while_clickhouse_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "erasure_ledger_days", 14)
    now = datetime.now(UTC)
    young, old = now - timedelta(days=10), now - timedelta(days=20)
    # Past the 89 days a ledger read acts on, inside the 90 the TTL keeps; then past both.
    last, past = now - timedelta(days=89, hours=12), now - timedelta(days=91)
    rows = {
        "done_young": (young, young, None),
        "done_old": (old, old, None),
        "open_old": (old, None, None),
        "abandoned_old": (old, None, old),
        "open_last": (last, None, None),
        "open_past": (past, None, None),
        "abandoned_past": (past, None, past),
    }
    ids = {name: uuid.uuid4() for name in rows}
    async with _ledger(monkeypatch) as admin:
        for name, (requested, completed, abandoned) in rows.items():
            await admin.execute(
                _INSERT, ORG, ids[name], "namespace", NS, requested, completed, abandoned
            )
        while await pg_ledger.sweep(2):
            pass
        named = {v: k for k, v in ids.items()}
        left = await admin.fetch("SELECT id FROM loom.erasure_ledger")
        assert {named[r["id"]] for r in left} == {
            "done_young",
            "open_old",
            "abandoned_old",
            "open_last",
        }
        # The fences hold on that last day, as ClickHouse's do; a source add, as ClickHouse's
        # `open_namespace_erasures`, no longer waits for a saga the recovery worker will not
        # resume.
        since_s = int(now.timestamp())
        found = await pg_ledger.unfinished_since(ORG, since_s, 0)
        assert ids["open_last"] in {uuid.UUID(r["erasure_id"]) for r in found}
        assert len(await pg_ledger.open_namespace_erasures(ORG)) == 1
