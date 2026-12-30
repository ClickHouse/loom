"""`loom cell move` end to end between two migrated cells and a router: `plan`, `precopy`
while a writer keeps writing the org at the source, then `apply` under the same writer,
whose writes the fence refuses from the `moving` commit on. Another org writes throughout
into the source's ClickHouse partition that holds the org's rows. A first `apply`, held at
the seal by a C1 reader whose window would pass `--max-window`, lifts (exit 3): C1 serves
the org again and C2's registry holds no row of it. Afterwards both cells hold the same
rows of the org, the router places it on the target and the feed carries the change, the
source's row is `moved` naming the target and the target's is `held`, the target's
registry and audit trail hold the org, a token the source minted before the move answers
409 `WRONG_CELL` there naming the target's host, and `apply` again finds the flip done.

`precopy` refuses until an erasure's receipt waits for the move (`cell_move.RECEIPT_HOLD`),
so the test runs its steps through the command's own wiring; and every command refuses until
a build sends every mutation of an org's rows through `mutate_org`
(`org_move.MUTATIONS_MIGRATION`), so each runs with that marker at the reader marker, which
these cells' processes reach.

A second org moves without a writer, and `remove` refuses until `backed-up` records the
target's backups, then empties the source of it, a refresh target's fold of it included:
the source keeps its `moved` row and gains one `org.move_out` audit row digesting the org's
earlier audit day, the target's row is `held` with no move, and the router records the
move `done` with its cells freed.

`LOOM_MOVE_ROWS` sets the org's rows (default 2,000, nine in ten in ClickHouse); the
window the run reports is printed, the measurement docs/architecture/cells.md cites.

Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import ssl
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.core import cell_triggers
from tests.integration._cell_each_fleet import _cell_env, _register, child
from tests.integration._pg_database import create_database, drop_database
from tests.integration._ports import free_port
from tests.integration._resources import ch_client_from_env, ch_target
from tests.integration._spawn import ROOT, loom_server
from tests.integration._tls_pair import private_file, tls_pair

ROWS = int(os.environ.get("LOOM_MOVE_ROWS", "2000"))
_CHECKED = {"loom.tenancy_checked": "on"}
# `loom cell move` with the mutations marker set, and `precopy`'s steps, which the command
# refuses for now, through its wiring.
_ENTRY = (
    "import sys\n"
    "from server.cli import cell_move, main\n"
    "from server.core import org_move\n"
    "org_move.MUTATIONS_MIGRATION = org_move.READER_MIGRATION\n"
    "cell_move.cmd_precopy = lambda args: cell_move._run(\n"
    "    args, lambda cells, d: cell_move.precopy(cells, d, args.org, threads=4)\n"
    ")\n"
    "sys.exit(main(sys.argv[1:]))\n"
)


def _org_name() -> str:
    # Every row of these orgs lives in the test's own databases, dropped at its end.
    return f"move-{uuid.uuid4().hex[:12]}"


@contextmanager
def _cells(home: Path, org: str) -> Iterator[dict[str, Any]]:
    """A router over TLS and two migrated, prepared cells, `alpha` holding `org`."""
    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    ch_target()
    home.mkdir(mode=0o700)
    certificate = tls_pair(home, "trusted")
    operator = "lco_" + secrets.token_hex(64)
    router_port = free_port()
    router = f"https://127.0.0.1:{router_port}"
    with ExitStack() as stack:
        router_name, router_dsn = asyncio.run(create_database(admin))
        stack.callback(lambda: asyncio.run(drop_database(admin, router_name)))
        router_env = {
            "LOOM_ENV_FILE": "",
            "LOOM_ROUTER_PG_DSN": router_dsn,
            "LOOM_PG_DSN": "",
            "LOOM_TLS_CERT_FILE": "",
            "LOOM_TLS_KEY_FILE": "",
            "LOOM_ROUTER_OPERATOR_SHA256": hashlib.sha256(operator.encode()).hexdigest(),
        }
        child(["server.cli", "router", "migrate"], router_env)
        stack.enter_context(
            loom_server(
                "move-router", router_env, port=router_port, tls_files=certificate, router=True
            )
        )
        ch = ch_client_from_env(database="default")
        stack.callback(ch.close)
        cells: dict[str, Any] = {}
        for name, held in (("alpha", org), ("beta", _org_name())):
            database = "move_" + uuid.uuid4().hex[:12]
            for db in (database, database + "_telemetry"):
                ch.command(f"CREATE DATABASE `{db}`")
                stack.callback(ch.command, f"DROP DATABASE `{db}` SYNC")
            pg_name, dsn = asyncio.run(create_database(admin))
            stack.callback(lambda n=pg_name: asyncio.run(drop_database(admin, n)))
            env = _cell_env(name, dsn, database, router, certificate[0])
            child(["server.cli", "migrate"], env)
            result = home / f"{name}.json"
            child(["tests.integration.fixtures.cell_each_seed", str(result), held], env)
            node = {
                "cell": name,
                "env": env,
                "dsn": dsn,
                "database": database,
                "origin": env["LOOM_PUBLIC_BASE_URL"],
                "credential": env["LOOM_CELL_ROUTER_TOKEN"],
                **json.loads(result.read_text()),
            }
            asyncio.run(_register(router_dsn, node))
            cells[name] = node
        source_env = home / "private"
        source_env.mkdir(mode=0o700)
        store = {k: v for k, v in os.environ.items() if k.startswith("LOOM_CH_")}
        values = {**store, **cells["alpha"]["env"]}
        env_file = private_file(
            source_env / "alpha.env",
            "".join(f"{k}={v}\n" for k, v in values.items() if v and k.startswith("LOOM_")),
        )
        yield {
            "router": router,
            "router_dsn": router_dsn,
            "operator": operator,
            "certificate": certificate,
            "ca": certificate[0],
            "env_file": env_file,
            **cells,
        }


async def _prepare(fleet: dict[str, Any], org: str) -> None:
    """Both cells' org triggers and fences, the org's registry row at C1, its placement and
    directory row at the router, and its rows at C1."""
    import asyncpg

    for name in ("alpha", "beta"):
        conn = await asyncpg.connect(fleet[name]["dsn"])
        try:
            await cell_triggers.ensure(conn)
        finally:
            await conn.close()
    c1 = await asyncpg.connect(fleet["alpha"]["dsn"], server_settings=_CHECKED)
    try:
        await c1.execute(
            "INSERT INTO loom.orgs (org, state, display_name, origin, version, created_at, "
            "updated_at, owner_claim_version, change_seq) VALUES ($1, 'active', $1, 'admin', "
            "1, now(), now(), 0, nextval('loom.orgs_change_seq'))",
            org,
        )
        await c1.execute(
            "INSERT INTO loom.cursors (org, consumer, namespace, scope, value) "
            "SELECT $1, 'move', 'ns' || (g % 4), 'scope-' || g, md5(g::text) "
            "FROM generate_series(1, $2) AS g",
            org,
            max(1, ROWS // 10),
        )
    finally:
        await c1.close()
    router = await asyncpg.connect(fleet["router_dsn"])
    try:
        await router.execute(
            "INSERT INTO loom_router.placements (org, cell) VALUES ($1, 'alpha')", org
        )
        await router.execute(
            "UPDATE loom_router.cells SET placed = placed + 1 WHERE cell = 'alpha'"
        )
        await router.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, origin, version) "
            "VALUES ($1, 'active', $1, 'admin', 1)",
            org,
        )
    finally:
        await router.close()
    ch = ch_client_from_env(database=fleet["alpha"]["database"])
    try:
        ch.command(
            "INSERT INTO search_misses (org, namespace, miss_id, asker, normalized) "
            f"SELECT '{org}', concat('ns', toString(number % 4)), toString(number), 'a', "
            f"repeat('q', 40) FROM numbers({ROWS - max(1, ROWS // 10)})"
        )
    finally:
        ch.close()


async def _move(
    fleet: dict[str, Any], org: str, command: str, *extra: str, source: bool = True
) -> tuple[int, Any, float]:
    """`loom cell move <command>` with C2's configuration: its exit code, its printed
    answer and its seconds."""
    env = {
        **os.environ,
        **fleet["beta"]["env"],
        "LOOM_ROUTER_OPERATOR_TOKEN": fleet["operator"],
        "SSL_CERT_FILE": str(fleet["ca"]),
    }
    args = ["--org", org, "--to", "beta", *extra]
    if source:
        args += ["--source-env", str(fleet["env_file"])]
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _ENTRY,
        "cell",
        "move",
        command,
        *args,
        "--router",
        fleet["router"],
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=1800)
    seconds = time.monotonic() - started
    # The command prints no secret; its last lines say why it stopped.
    sys.stderr.write(err.decode()[-4000:])
    answer = json.loads(out) if proc.returncode == 0 and out.strip() else None
    return int(proc.returncode or 0), answer, seconds


async def _keep_writing(dsn: str, org: str, stop: asyncio.Event) -> dict[str, int]:
    """Write a new row of the org at C1 every few milliseconds until told to stop,
    counting the writes that landed and those the fence refused."""
    import asyncpg

    counts = {"landed": 0, "refused": 0}
    conn = await asyncpg.connect(dsn, server_settings=_CHECKED)
    try:
        i = 0
        while not stop.is_set():
            i += 1
            try:
                await conn.execute(
                    "INSERT INTO loom.cursors (org, consumer, namespace, scope, value) "
                    "VALUES ($1, 'live', 'ns0', $2, 'v')",
                    org,
                    f"live-{i}",
                )
                counts["landed"] += 1
            except asyncpg.PostgresError as e:
                assert e.sqlstate == "LT002", e.sqlstate
                counts["refused"] += 1
            await asyncio.sleep(0.02)
    finally:
        await conn.close()
    return counts


async def _other_org_writes(database: str, stop: asyncio.Event) -> int:
    """Insert a row of another org into C1's `search_misses` every few milliseconds until
    told to stop: the month partition that holds the moving org's rows, which every org
    shares as an unpartitioned table's one partition is shared. The inserts that landed."""
    ch = ch_client_from_env(database=database)
    landed = 0
    try:
        while not stop.is_set():
            landed += 1
            await asyncio.to_thread(
                ch.command,
                "INSERT INTO search_misses (org, namespace, miss_id, asker, normalized) "
                f"VALUES ('another-org', 'ns0', 'other-{landed}', 'a', 'q')",
            )
            await asyncio.sleep(0.05)
    finally:
        ch.close()
    return landed


async def _lifted_at_the_window(fleet: dict[str, Any], org: str) -> None:
    """A C1 reader that read the move's last change and then stopped reading (its row older
    than the quiet bound it records), whose window would hold the seal for five minutes:
    `apply --max-window 90s` lifts at the seal, and gives C1 the org back."""
    import asyncpg

    c1 = await asyncpg.connect(fleet["alpha"]["dsn"])
    c2 = await asyncpg.connect(fleet["beta"]["dsn"])
    try:
        await c1.execute(
            "INSERT INTO loom.cell_readers "
            "(participant, read_at, orgs_seq, window_s, quiet_s) "
            "SELECT 'slow-reader', now(), max(change_seq), 300, 1 FROM loom.tenancy"
        )
        code, _, _ = await _move(fleet, org, "apply", "--max-window", "90s")
        assert code == 3
        row = await c1.fetchrow("SELECT state FROM loom.tenancy WHERE org = $1", org)
        assert row["state"] == "held"
        assert await c2.fetchval("SELECT count(*) FROM loom.orgs WHERE org = $1", org) == 0
        await c1.execute("DELETE FROM loom.cell_readers WHERE participant = 'slow-reader'")
    finally:
        await c1.close()
        await c2.close()
    ch = ch_client_from_env(database=fleet["alpha"]["database"])
    try:
        # The constraints are gone: C1 takes the org's inserts again.
        ch.command(
            "INSERT INTO search_misses (org, namespace, miss_id, asker, normalized) "
            f"VALUES ('{org}', 'ns0', 'after-lift', 'a', 'q')"
        )
    finally:
        ch.close()


async def _pg_rows(dsn: str, org: str) -> list[tuple[Any, ...]]:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT * FROM loom.cursors WHERE org = $1 ORDER BY consumer, namespace, scope", org
        )
        return [tuple(r) for r in rows]
    finally:
        await conn.close()


def _ch_fingerprint(database: str, org: str) -> str:
    ch = ch_client_from_env(database=database)
    try:
        return str(
            ch.command(
                "SELECT concat(toString(count()), ':', toString(sum(cityHash64(miss_id, "
                f"namespace, normalized)))) FROM search_misses WHERE org = '{org}'"
            )
        )
    finally:
        ch.close()


def test_an_org_moves_under_load_and_both_cells_hold_its_rows(tmp_path: Path) -> None:
    org = _org_name()
    with _cells(tmp_path / "cells", org) as fleet:
        asyncio.run(_move_and_check(fleet, org))


async def _move_and_check(fleet: dict[str, Any], org: str) -> None:
    import asyncpg

    await _prepare(fleet, org)
    c1_dsn, c2_dsn = fleet["alpha"]["dsn"], fleet["beta"]["dsn"]
    # A CLI that declares an org runs without the cell's router credential.
    minted = child(
        ["server.cli", "mint-token", "--subject", "sa:mover", "--org", org]
        + ["--namespaces", "ns0", "--roles", "viewer", "--ttl-days", "1"],
        {**fleet["alpha"]["env"], "LOOM_CELL_ROUTER_TOKEN": ""},
    )
    c1_token = minted.stdout.strip()
    assert (await _move(fleet, org, "plan"))[0] == 0

    stop = asyncio.Event()
    writer = asyncio.create_task(_keep_writing(c1_dsn, org, stop))
    other = asyncio.create_task(_other_org_writes(fleet["alpha"]["database"], stop))
    code, precopied, precopy_s = await _move(fleet, org, "precopy")
    assert code == 0, precopied
    await _lifted_at_the_window(fleet, org)
    code, applied, apply_s = await _move(fleet, org, "apply")
    stop.set()
    counts = await writer
    assert await other > 0
    assert code == 0
    assert applied["state"] == "flipped" and applied["switched"] is True
    assert counts["landed"] > 0 and counts["refused"] > 0
    print(
        f"\nmove of {ROWS} rows: precopy {precopy_s:.1f} s, apply {apply_s:.1f} s, "
        f"write pause {applied['write_pause_s']} s, read pause {applied['read_pause_s']} s, "
        f"passes {applied['passes']}"
    )

    assert await _pg_rows(c2_dsn, org) == await _pg_rows(c1_dsn, org)
    assert _ch_fingerprint(fleet["beta"]["database"], org) == _ch_fingerprint(
        fleet["alpha"]["database"], org
    )
    c1 = await asyncpg.connect(c1_dsn)
    c2 = await asyncpg.connect(c2_dsn)
    router = await asyncpg.connect(fleet["router_dsn"])
    try:
        row = await c1.fetchrow(
            "SELECT state, peer_cell, peer_host FROM loom.tenancy WHERE org = $1", org
        )
        assert (row["state"], row["peer_cell"]) == ("moved", "beta") and row["peer_host"]
        peer_host = row["peer_host"]
        row = await c2.fetchrow(
            "SELECT state, peer_cell, source_residue FROM loom.tenancy WHERE org = $1", org
        )
        assert tuple(row) == ("held", "alpha", True)
        assert await c2.fetchval("SELECT state FROM loom.orgs WHERE org = $1", org) == "active"
        placed = await router.fetchval(
            "SELECT cell FROM loom_router.placements WHERE org = $1", org
        )
        assert placed == "beta"
        assert (
            await router.fetchval(
                "SELECT count(*) FROM loom_router.placement_moves WHERE org = $1", org
            )
            == 1
        )
        assert (
            await router.fetchval("SELECT seq FROM loom_router.org_feed WHERE org = $1", org)
            is not None
        )
    finally:
        for conn in (c1, c2, router):
            await conn.close()
    ch = ch_client_from_env(database=fleet["beta"]["database"])
    try:
        moved_in = ch.command(
            f"SELECT count() FROM audit_log WHERE org = '{org}' AND event_type = 'org.move_in'"
        )
    finally:
        ch.close()
    assert int(moved_in) == 1
    _assert_wrong_cell(fleet, c1_token, peer_host)

    # A second run finds the flip done and changes nothing.
    code, again, _ = await _move(fleet, org, "apply")
    assert code == 0 and again["state"] == "flipped"
    assert await _pg_rows(c2_dsn, org) == await _pg_rows(c1_dsn, org)


def _assert_wrong_cell(fleet: dict[str, Any], token: str, host: str) -> None:
    """C1, started after the move, answers its own token 409 `WRONG_CELL` naming C2."""
    origin = fleet["alpha"]["origin"]
    port = int(origin.rsplit(":", 1)[1])
    with (
        loom_server("move-alpha", fleet["alpha"]["env"], port=port, tls_files=fleet["certificate"]),
        httpx.Client(
            verify=ssl.create_default_context(cafile=str(fleet["ca"])), trust_env=False
        ) as client,
    ):
        answer = client.post(
            origin + "/v1/memory.search",
            headers={"Authorization": "Bearer " + token},
            json={"namespace": "ns0", "query": "moved"},
            timeout=30,
        )
    assert answer.status_code == 409, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["cell"], detail["reason"]) == ("WRONG_CELL", "beta", "moved")
    assert detail["host"] == host


def test_removal_empties_the_source_and_ends_the_move(tmp_path: Path) -> None:
    org = _org_name()
    with _cells(tmp_path / "cells", org) as fleet:
        asyncio.run(_remove_and_check(fleet, org))


async def _remove_and_check(fleet: dict[str, Any], org: str) -> None:
    import asyncpg

    await _prepare(fleet, org)
    ch = ch_client_from_env(database=fleet["alpha"]["database"])
    try:
        ch.command(
            "INSERT INTO audit_log (ts, event_type, org, namespace, actor, subject, "
            f"request_id, row_hash) VALUES (now64(3) - INTERVAL 1 DAY, 'test.event', '{org}', "
            "'ns0', 'tester', '{}', 'r1', repeat('a', 64))"
        )
    finally:
        ch.close()
    for command in ("precopy", "apply"):
        assert (await _move(fleet, org, command))[0] == 0
    ch = ch_client_from_env(database=fleet["alpha"]["database"])
    try:
        # A refresh at C1 after the flip folds the org's rows there into a refresh target,
        # which the move does not fence and no refresh empties.
        ch.command(
            "INSERT INTO subject_last_seen (org, subject, last_seen) "
            f"SELECT '{org}', 'u1', maxState(now64(3))"
        )
    finally:
        ch.close()
    # No backup of the target is recorded yet.
    assert (await _move(fleet, org, "remove"))[0] == 2

    router = await asyncpg.connect(fleet["router_dsn"])
    try:
        # The flip two hours back, so a backup an hour past it has started by now.
        async with router.transaction():
            await router.execute("SET LOCAL session_replication_role = replica")
            await router.execute(
                "UPDATE loom_router.placement_moves SET flipped_at = flipped_at - "
                "interval '2 hours' WHERE org = $1",
                org,
            )
        flipped = await router.fetchval(
            "SELECT flipped_at FROM loom_router.placement_moves WHERE org = $1", org
        )
    finally:
        await router.close()
    early = (flipped + timedelta(minutes=30)).isoformat()
    late = (flipped + timedelta(minutes=61)).isoformat()
    for start, code in ((early, 2), (late, 0)):
        backups = ["--postgres-start", late, "--postgres-backup", "base-1"]
        got = await _move(
            fleet, org, "backed-up", *backups, "--clickhouse-start", start, source=False
        )
        assert got[0] == code

    code, removed, _ = await _move(fleet, org, "remove")
    assert code == 0 and removed["state"] == "done" and removed["anchor_written"] is True
    assert await _pg_rows(fleet["alpha"]["dsn"], org) == []
    assert _ch_fingerprint(fleet["alpha"]["database"], org).startswith("0:")
    assert await _pg_rows(fleet["beta"]["dsn"], org) != []

    c1 = await asyncpg.connect(fleet["alpha"]["dsn"])
    c2 = await asyncpg.connect(fleet["beta"]["dsn"])
    router = await asyncpg.connect(fleet["router_dsn"])
    try:
        row = await c1.fetchrow(
            "SELECT state, move_id, peer_cell FROM loom.tenancy WHERE org = $1", org
        )
        assert tuple(row) == ("moved", None, "beta")
        assert await c1.fetchval("SELECT count(*) FROM loom.orgs WHERE org = $1", org) == 0
        row = await c2.fetchrow(
            "SELECT state, move_id, source_residue FROM loom.tenancy WHERE org = $1", org
        )
        assert tuple(row) == ("held", None, False)
        # The move's fence is off both cells' tables.
        fences = (
            "SELECT count(*) FROM pg_trigger WHERE tgname = $1 AND tgrelid IN "
            "(SELECT oid FROM pg_class WHERE relnamespace = 'loom'::regnamespace)"
        )
        for conn in (c1, c2):
            assert await conn.fetchval(fences, cell_triggers.FENCE_TRIGGER) == 0
        move = await router.fetchrow(
            "SELECT move_id, state, removing_at FROM loom_router.moves WHERE org = $1", org
        )
        assert move["state"] == "done" and move["removing_at"] is not None
        held = await router.fetchval(
            "SELECT count(*) FROM loom_router.move_cells WHERE move_id = $1", move["move_id"]
        )
        assert held == 0
    finally:
        for conn in (c1, c2, router):
            await conn.close()
    for name, expected in (("alpha", 1), ("beta", 0)):
        ch = ch_client_from_env(database=fleet[name]["database"])
        try:
            anchors = ch.query(
                f"SELECT subject FROM audit_log WHERE org = '{org}' AND event_type = 'org.move_out'"
            ).result_rows
            folds = ch.command(f"SELECT count() FROM subject_last_seen WHERE org = '{org}'")
        finally:
            ch.close()
        if name == "alpha":
            assert int(folds) == 0
        assert len(anchors) == expected
        if expected:
            subject = json.loads(anchors[0][0])
            assert subject["move_id"] == move["move_id"] and subject["to_cell"] == "beta"
            assert [d["rows"] for d in subject["days"]] == [1]

    # A second run finds the move done.
    code, again, _ = await _move(fleet, org, "remove")
    assert code == 0 and again["state"] == "done"
