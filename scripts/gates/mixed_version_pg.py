"""Builds N-1 and N side by side on one Postgres and one ClickHouse, under the Postgres
authority (a rolling upgrade of a Postgres deployment).

Boots the base build (default: the merge base with origin/main) on empty stores, then this
checkout, which applies its newer migrations, then the base again on the newer schema. The
two serve one deployment with one publication lane between them, so the gate knows which
process sends. Then it checks:

- what each build commits, and its revision by the other build, is published once:
  ClickHouse holds every revision the journal holds, each head at its version, and each
  commit's audit row once;
- a lane killed mid-send: the process holding the lane is killed while an insert of its
  pass runs (a materialized view holds each audit insert for a while); the other build
  takes the lane over, every revision lands and each audit row lands once, the one in
  flight included. Run twice, so each build takes over from the other;
- an erasure through each build, of a user and of a namespace whose memories both builds
  wrote and revised, completes, and the census of each build (`residue_census`) finds no
  row left in scope in Postgres or ClickHouse; a memory outside the scope stays.

`scripts/gates/mixed_version.py` checks two builds on one ClickHouse alone.

    python scripts/gates/mixed_version_pg.py [--base REV] [--keep] [--require]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file: this checkout's server, not an installed one
    sys.path.insert(0, str(ROOT))

from scripts.gates.mixed_version import (  # noqa: E402
    CH_IMAGE,
    CH_PASSWORD,
    Server,
    _free_port,
    _skip,
    base_tree,
    clickhouse_run_args,
    mint,
    sql,
    wait_clickhouse,
)

PG_IMAGE = os.environ.get("LOOM_PG_IMAGE", "postgres:16")
# The stores live for one run: their data in memory, Postgres without fsync. ClickHouse's
# directories belong to its user (101), so the image's entrypoint changes no owner under
# them, where the dictionaries are mounted read-only.
CH_OPTIONS = (
    "--tmpfs",
    "/var/lib/clickhouse:rw,size=2g,uid=101,gid=101",
    "--tmpfs",
    "/var/log/clickhouse-server:rw,uid=101,gid=101",
    "--memory",
    "3g",
    "--cpus",
    "4",
)
PG_OPTIONS = ("--tmpfs", "/var/lib/postgresql/data:rw,size=1g", "--memory", "1g", "--cpus", "4")
PG_SETTINGS = ("-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off")
# The one publication lane's slot (`server.memory.app.pg_lanes`).
LANE = "publish_lane/0"
# How long the deliveries and audit outbox rows of the gate's writes may take to settle:
# a takeover waits out the lane slot's TTL, the claim's lease and the insert bound, and the
# outbox publisher may wait for the workers' lease to move.
SETTLE_S = 180.0
# Seconds the gate's view holds each insert into loom.audit_log while a lane is killed, and
# how long the gate waits for the lane to hold a claim.
HOLD_S = 2
CLAIM_WAIT_S = 30.0
# How long an erasure may take to answer: it waits out its publishers and the insert bound.
ERASE_S = 600.0
# Runs in each build's tree with its stores: the build's census of an erasure's scope,
# printed as the counts above zero. Arguments: org, scope type, scope value.
CENSUS = """
import asyncio, json, sys
from server.erasure.app.saga_steps import census_contact_keys, census_spellings
from server.erasure.store import census
from tests.integration._stores import stores

org, scope_type, scope_value = sys.argv[1:]


async def main():
    async with stores():
        counts = await census.residue_census(
            org,
            scope_type,
            scope_value,
            spellings=await census_spellings(org, scope_type, scope_value),
            contact_keys=await census_contact_keys(org, scope_type, scope_value),
        )
    print(json.dumps({table: n for table, n in counts.items() if n}))


asyncio.run(main())
"""


def holder_pid(holder: str) -> int:
    """The process id in a lease holder's name (`leases.default_holder`: host:pid:nonce)."""
    return int(holder.rsplit(":", 2)[1])


def missed(committed: set[tuple[Any, ...]], published: set[tuple[Any, ...]]) -> list[str]:
    """The committed revisions ClickHouse lacks, each as text."""
    return sorted(" ".join(map(str, row)) for row in committed - published)


def twice(counts: dict[str, int]) -> list[str]:
    """The audit row hashes ClickHouse holds more than once."""
    return sorted(h for h, n in counts.items() if n > 1)


class Stores:
    """The run's ClickHouse and Postgres, removed by their exact names at the end."""

    def __init__(self, keep: bool) -> None:
        self.keep = keep
        self.names: list[str] = []
        self.prefix = f"loom-mixed-pg-{os.getpid()}"

    def clickhouse(self) -> int:
        port = _free_port()
        name = f"{self.prefix}-ch"
        cmd = [*clickhouse_run_args(name, port), *CH_OPTIONS, CH_IMAGE]
        subprocess.run(cmd, check=True, capture_output=True)
        self.names.append(name)
        wait_clickhouse(port)
        return port

    def postgres(self) -> str:
        port = _free_port()
        name = f"{self.prefix}-pg"
        subprocess.run(
            ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:5432", *PG_OPTIONS]
            + ["-e", "POSTGRES_USER=loom", "-e", f"POSTGRES_PASSWORD={CH_PASSWORD}"]
            + ["-e", "POSTGRES_DB=loom", PG_IMAGE, *PG_SETTINGS],
            check=True,
            capture_output=True,
        )
        self.names.append(name)
        # The image's init serves the socket alone first; TCP answers once it is done.
        ready = ["docker", "exec", name, "pg_isready", "-U", "loom", "-h", "127.0.0.1"]
        _wait(lambda: subprocess.run(ready, capture_output=True).returncode == 0, 120)
        return f"postgres://loom:{CH_PASSWORD}@127.0.0.1:{port}/loom"

    def close(self) -> None:
        if self.keep:
            print("kept: " + " ".join(self.names))
            return
        for name in self.names:
            # `-v`: both images declare their data directory as an anonymous volume.
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def _wait(ok: Callable[[], Any], seconds: float, pause: float = 1.0) -> Any:
    """`ok()`'s first true answer within `seconds`, else None."""
    deadline = time.monotonic() + seconds
    while True:
        with contextlib.suppress(Exception):
            if answer := ok():
                return answer
        if time.monotonic() > deadline:
            return None
        time.sleep(pause)


def pg_rows(dsn: str, query: str, *args: Any) -> list[tuple[Any, ...]]:
    async def fetch() -> list[tuple[Any, ...]]:
        conn = await asyncpg.connect(dsn)
        try:
            return [tuple(r) for r in await conn.fetch(query, *args)]
        finally:
            await conn.close()

    return asyncio.run(fetch())


class PgServer(Server):
    """One Loom process of one build under the Postgres authority, in the deployment the
    gate's processes share, so the one holding the workers' lease runs them."""

    def __init__(self, name: str, tree: Path, ch_port: int, logs: Path, pg_dsn: str) -> None:
        super().__init__(name, tree, ch_port, logs)
        self.pg_dsn = pg_dsn
        self.workers = "auto"

    def env(self) -> dict[str, str]:
        env = super().env()
        env.pop("LOOM_CONFLICT_THRESHOLD")  # the default: no two of the gate's writes conflict
        env.update(
            LOOM_STORAGE_AUTHORITY="postgres",
            LOOM_PG_DSN=self.pg_dsn,
            LOOM_PG_DURABILITY="local",  # one Postgres with no standby
            LOOM_PG_PUBLISH_LANES="1",
            LOOM_WORKERS_PROCESS="inline",
            LOOM_SUPERVISOR_LEASE_TTL_S="24",
            # A short insert bound, which a takeover's audit rows and an erasure wait out.
            LOOM_CH_TIMEOUT_WRITE_S="10",
        )
        return env

    def kill(self) -> None:
        """SIGKILL, as a replica that crashes: no stop hook runs, so its leases and claims
        stay until they run out."""
        if self.proc is not None:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        self.proc = None

    def census(self, org: str, scope_type: str, scope_value: str) -> dict[str, int]:
        """This build's residue census of the scope (`CENSUS`)."""
        done = subprocess.run(
            [sys.executable, "-c", CENSUS, org, scope_type, scope_value],
            cwd=self.tree,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=300,
        )
        if done.returncode != 0:
            raise AssertionError(f"{self.name} census: {done.stderr[-4000:]}")
        return dict(json.loads(done.stdout.strip().splitlines()[-1]))


class Scenario:
    """The checks, each run through both builds."""

    def __init__(self, base: PgServer, head: PgServer, ch_port: int, pg_dsn: str) -> None:
        self.builds = (base, head)
        self.ch_port, self.pg_dsn = ch_port, pg_dsn
        self.org = f"mixed-pg-{uuid.uuid4().hex[:8]}"
        # An org admin's own token: a user erasure is the org's.
        self.token = mint(self.org, "*", role="org_admin")
        self.failures: list[str] = []

    def check(self, cond: bool, what: str) -> None:
        print(("  ok    " if cond else "  FAIL  ") + what)
        if not cond:
            self.failures.append(what)

    def run_all(self) -> list[str]:
        self.commits_across()
        self.lane_killed_mid_send()
        self.erasures_across()
        return self.failures

    def other(self, build: PgServer) -> PgServer:
        return self.builds[1] if build is self.builds[0] else self.builds[0]

    def write(self, build: PgServer, ns: str, key: str, user: str = "gate") -> None:
        body = {
            "org": self.org,
            "namespace": ns,
            "agent": "gate",
            "user_id": user,
            "memory_key": key,
            "memory_type": "semantic",
            "value": f"{key} as {build.name} wrote it, {uuid.uuid4().hex}",
            "labels": [],  # content from outside Loom: a bot's write declares where it came from
        }
        # A writer of its own for each namespace: a bot's write that declares content from
        # outside Loom is refused once its run read another namespace.
        build.call(mint(self.org, ns, subject=f"sa:gate-{ns}"), "memory.set", body)

    def settled(self) -> bool:
        """Whether every delivery of the org settled and its audit outbox is empty, within
        SETTLE_S; prints what is still owed when not."""
        owed = (
            "SELECT (SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND NOT settled)"
            " + (SELECT count(*) FROM loom.audit_outbox WHERE org = $1)"
        )
        if _wait(lambda: pg_rows(self.pg_dsn, owed, self.org)[0][0] == 0, SETTLE_S):
            return True
        print(f"  still owed: {pg_rows(self.pg_dsn, owed, self.org)[0][0]}")
        return False

    def published_once(self, namespaces: list[str], what: str) -> None:
        """ClickHouse holds every revision the journal of `namespaces` holds, each head at
        its version, and each commit's audit row once."""
        self.check(self.settled(), f"{what}: every delivery settles")
        journal = pg_rows(
            self.pg_dsn,
            "SELECT namespace, memory_id::text, version, payload->'audit'->>'row_hash' "
            "FROM loom.memory_journal WHERE org = $1 AND namespace = ANY($2::text[])",
            self.org,
            namespaces,
        )
        heads = pg_rows(
            self.pg_dsn,
            "SELECT namespace, memory_id::text, version FROM loom.memory_current "
            "WHERE org = $1 AND namespace = ANY($2::text[])",
            self.org,
            namespaces,
        )
        params = {"org": self.org, "ns": json.dumps(namespaces)}
        where = "org = {org:String} AND has(JSONExtract({ns:String}, 'Array(String)'), namespace)"

        def ch(query: str) -> set[tuple[str, ...]]:
            text = sql(self.ch_port, query + " FORMAT TSV", params)
            return {tuple(line.split("\t")) for line in text.splitlines()}

        revision = "SELECT namespace, toString(memory_id), version FROM loom"
        versions = ch(f"{revision}.memory_versions WHERE {where}")
        rows = ch(f"{revision}.memory FINAL WHERE {where}")
        audits = ch(
            "SELECT row_hash, count() FROM loom.audit_log "
            f"WHERE {where} AND row_hash != '' GROUP BY row_hash"
        )
        counts = {h: int(n) for h, n in audits}
        committed = {(ns, mid, str(v)) for ns, mid, v, _ in journal}
        lost = missed(committed, versions) + missed({tuple(map(str, h)) for h in heads}, rows)
        owed = {h for *_, h in journal if h} - set(counts)
        published = f"{what}: {len(committed)} revisions published {lost}"
        self.check(bool(journal) and not lost, published)
        self.check(not owed, f"{what}: each commit's audit row landed {sorted(owed)}")
        self.check(not twice(counts), f"{what}: each audit row landed once {twice(counts)}")

    def commits_across(self) -> None:
        """Each build commits, and revises what the other committed."""
        print("commits through both builds")
        ns = "across"
        for build in self.builds:
            for i in range(3):
                self.write(build, ns, f"{build.name}-{i}")
        for build in self.builds:
            self.write(build, ns, f"{self.other(build).name}-0")
        self.published_once([ns], "commits and revisions through both builds")

    def lane_holder(self) -> PgServer | None:
        live = (
            "SELECT holder FROM loom.leases "
            "WHERE name = $1 AND renewed_at + make_interval(secs => ttl_s) >= now()"
        )
        rows = pg_rows(self.pg_dsn, live, LANE)
        pid = holder_pid(rows[0][0]) if rows else 0
        return next((b for b in self.builds if b.proc and b.proc.pid == pid), None)

    def claimed(self) -> int:
        """How many deliveries of the org a publish holds (`held`)."""
        held = "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND held"
        return int(pg_rows(self.pg_dsn, held, self.org)[0][0])

    @contextlib.contextmanager
    def held_audits(self) -> Iterator[None]:
        """Each insert into `loom.audit_log` held for HOLD_S, by a materialized view in a
        database of the gate's own, which runs in the insert."""
        for statement in (
            "CREATE DATABASE IF NOT EXISTS mixed_gate",
            "CREATE TABLE mixed_gate.sink (s UInt8) ENGINE = Null",
            "CREATE MATERIALIZED VIEW mixed_gate.hold TO mixed_gate.sink "
            f"AS SELECT sleep({HOLD_S}) AS s FROM loom.audit_log",
        ):
            sql(self.ch_port, statement)
        try:
            yield
        finally:
            sql(self.ch_port, "DROP DATABASE mixed_gate SYNC")

    def lane_killed_mid_send(self) -> None:
        """The process holding the lane is killed while a pass's sends run, and the other
        build takes the lane over: twice, so each build takes over from the other."""
        for _ in self.builds:
            self.kill_lane_holder()

    def kill_lane_holder(self) -> None:
        victim = _wait(self.lane_holder, 60)
        if victim is None:
            self.check(False, "a process of either build holds the lane")
            return
        survivor = self.other(victim)
        ns = f"lane-{victim.name}"
        print(f"{victim.name}'s lane is killed mid-send; {survivor.name}'s takes over")
        with self.held_audits():
            for i in range(4):
                self.write(victim, ns, f"k{i}")
            claimed = _wait(self.claimed, CLAIM_WAIT_S, 0.05)
            victim.kill()
            self.check(bool(claimed), f"{victim.name} is killed holding a claim")
            self.published_once([ns], f"after {victim.name}'s lane was killed")
        took_over = _wait(lambda: self.lane_holder() is survivor, 60)
        self.check(took_over is not None, f"{survivor.name} holds the lane")
        victim.start()

    def erasures_across(self) -> None:
        """An erasure through each build of a user and of a namespace both builds wrote,
        each counted by both builds' census."""
        for eraser in self.builds:
            for scope_type in ("user_id", "namespace"):
                tag = f"{eraser.name}-{scope_type.replace('_', '-')}"
                ns, subject = f"erase-{tag}", f"subject-{tag}"
                print(f"{eraser.name} erases a {scope_type} scope both builds wrote")
                for build in self.builds:
                    for i in range(2):
                        self.write(build, ns, f"{build.name}-{i}", subject)
                for build in self.builds:
                    self.write(build, ns, f"{self.other(build).name}-0", subject)
                # Out of the scope: another user's memory, or another namespace's.
                kept_ns = ns if scope_type == "user_id" else f"{ns}-kept"
                self.write(eraser, kept_ns, "kept", f"keeper-{tag}")
                self.check(self.settled(), f"{tag}: every delivery settles before the erasure")
                value = subject if scope_type == "user_id" else ns
                body = {
                    "org": self.org,
                    "scope_type": scope_type,
                    "scope_value": value,
                    "requester": "mixed-version-pg",
                }
                answer = eraser.call(self.token, "erasure.request", body, timeout_s=ERASE_S)
                self.check(
                    answer.get("status") == "completed",
                    f"{tag}: the erasure completes {answer.get('status')} "
                    f"{answer.get('failure_reason') or ''}",
                )
                for build in self.builds:
                    left = build.census(self.org, scope_type, value)
                    self.check(not left, f"{tag}: {build.name}'s census finds nothing left {left}")
                kept = pg_rows(
                    self.pg_dsn,
                    "SELECT count(*) FROM loom.memory_current "
                    "WHERE org = $1 AND namespace = $2 AND memory_key = 'kept'",
                    self.org,
                    kept_ns,
                )[0][0]
                self.check(kept == 1, f"{tag}: the memory out of its scope stays")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--base", default="", help="the N-1 revision (default: merge base with origin/main)"
    )
    ap.add_argument("--keep", action="store_true", help="keep the stores and the logs")
    ap.add_argument(
        "--require", action="store_true", help="fail instead of skipping when it cannot run"
    )
    args = ap.parse_args(argv)
    if not shutil.which("docker") or not shutil.which("git"):
        return _skip("needs docker and git", required=args.require)
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return _skip("the docker daemon is not reachable", required=args.require)
    base = args.base
    if not base:
        mb = subprocess.run(
            ["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"],
            capture_output=True,
            text=True,
        )
        if mb.returncode != 0:
            return _skip(
                "no origin/main to take the base build from (pass --base)",
                required=args.require,
            )
        base = mb.stdout.strip()
    work = Path(tempfile.mkdtemp(prefix="loom-mixed-pg-"))
    stores = Stores(args.keep)
    servers: list[PgServer] = []
    failures: list[str] = []
    try:
        ch_port, pg_dsn = stores.clickhouse(), stores.postgres()
        old = PgServer("base", base_tree(base, work / "base"), ch_port, work, pg_dsn)
        new = PgServer("head", ROOT, ch_port, work, pg_dsn)
        servers += [old, new]
        try:
            print(f"base {base[:12]} boots on empty stores")
            old.start()
            print("head boots and applies its migrations")
            new.start()
            print("base restarts on head's schema")
            old.restart()
            failures = Scenario(old, new, ch_port, pg_dsn).run_all()
        except Exception:
            # Read while the stores are up: once they are removed, every log ends in the
            # build's failed reconnects, not in what failed the gate.
            for s in servers:
                print(f"--- {s.name} log tail ---\n{s.tail()}")
            raise
    finally:
        for s in servers:
            s.stop()
        stores.close()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            print(f"logs kept in {work}")
    if failures:
        print(f"mixed-version Postgres gate: {len(failures)} failure(s)")
        return 1
    print("mixed-version Postgres gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
