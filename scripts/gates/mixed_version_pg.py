"""Builds N-1 and N side by side on one Postgres and one ClickHouse, under the Postgres
authority (a rolling upgrade of a Postgres deployment).

Boots the base build (default: the merge base with origin/main) on empty stores, then this
checkout, which applies its newer migrations, then the base again on the newer schema. The
two serve one deployment with one publication lane between them, so the gate knows which
process sends. Then it checks:

- what each build commits, and its revision by the other build, is published once: each
  revision a build acknowledged is in the journal and each key's head is its last write;
  ClickHouse holds every revision the journal holds, each head at its version, and each
  commit's audit row once;
- a lane killed mid-send: the process holding the lane is killed while its pass's insert
  into `loom.audit_log` runs (a materialized view holds each such insert for a while); the
  other build takes the lane over, every revision lands and each audit row lands once, the
  one in flight included. Run twice, so each build takes over from the other;
- an erasure through each build, of a user and of a namespace whose memories both builds
  wrote and revised, completes, and the census of each build (`residue_census`) finds no row
  left in scope in Postgres or ClickHouse; a memory outside the scope stays in both;
- a redaction through each build of a version each build wrote records its
  `loom.memory_redactions` row and leaves no row of `loom.memory` or `loom.memory_versions`
  holding the text. Then the namespace's rows of those two tables go back to a copy taken
  before the redactions, as a restore to that point leaves them, and the redaction step of
  `loom reconcile --restored clickhouse`, run in each build's tree, reads what both builds
  redacted and scrubs those rows again.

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
from collections.abc import Callable, Iterator, Set
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file: this checkout's server, not an installed one
    sys.path.insert(0, str(ROOT))

from scripts.gates.mixed_version import (  # noqa: E402
    CH_PASSWORD,
    Server,
    _free_port,
    _skip,
    base_tree,
    clickhouse,
    mint,
    sql,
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
# how long the gate waits for the lane's pass to start such an insert.
HOLD_S = 2
SEND_WAIT_S = 30.0
# How long an erasure or a redaction may take to answer: it waits out its publishers and the
# insert bound.
ERASE_S = 600.0
# What each redacted version's text starts with, so ClickHouse is searched for it alone.
SECRET = "the vault code is"
# The ClickHouse tables whose rows hold a version's text: what the gate's restore puts back.
# In this order: `loom.memory_versions_mv` copies each insert into loom.memory into
# loom.memory_versions, and the delete from loom.memory_versions then removes the copies.
RESTORED_TABLES = ("memory", "memory_versions")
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
# Runs in each build's tree with its stores: the redaction step of `loom reconcile
# --restored clickhouse` (`server.cli.restore`), which reads the code registry a redaction
# checks, then runs again each redaction Postgres records after the restore point less the
# write margin. Prints [memory_id, version, outcome] for each. Argument: the point, in ISO
# 8601.
REPLAY = """
import asyncio, json, sys
from datetime import datetime
from server.code.app.index import repo_registry
from server.core import pg
from server.memory.app import restore_reconcile
from tests.integration._stores import stores

point = datetime.fromisoformat(sys.argv[1])


async def main():
    async with stores() as ch:
        if not await repo_registry.read_registry(ch):
            sys.exit(repo_registry.REGISTRY_UNREAD_MESSAGE)
        lost = await restore_reconcile.redactions_lost_by("clickhouse", point - pg.write_margin())
        done = [
            [str(e["memory_id"]), int(e["version"]),
             await restore_reconcile.replay_redaction(e, "clickhouse")]
            for e in lost
        ]
    print(json.dumps(done))


asyncio.run(main())
"""


def holder_pid(holder: str) -> int:
    """The process id in a lease holder's name (`leases.default_holder`: host:pid:nonce)."""
    return int(holder.rsplit(":", 2)[1])


def missed(expected: Set[tuple[Any, ...]], found: Set[tuple[Any, ...]]) -> list[str]:
    """The expected rows that were not found, each as text."""
    return sorted(" ".join(map(str, row)) for row in expected - found)


def lost(
    written: list[tuple[str, str, str]],
    journal: Set[tuple[str, ...]],
    heads: Set[tuple[str, ...]],
    versions: Set[tuple[str, ...]],
    rows: Set[tuple[str, ...]],
) -> list[str]:
    """What went missing between the builds' answers and ClickHouse: a revision a build
    acknowledged (`written`, as key, memory id, version) that the journal lacks, a key whose
    Postgres head is not its last write, and a journal revision (memory id, version) or a
    head (key, memory id, version) that ClickHouse lacks."""
    acked = {(mid, version) for _, mid, version in written}
    last = {key: (key, mid, version) for key, mid, version in written}
    return (
        missed(acked, journal)
        + missed(set(last.values()), heads)
        + missed(journal, versions)
        + missed(heads, rows)
    )


def twice(counts: dict[str, int]) -> list[str]:
    """The audit row hashes ClickHouse holds more than once."""
    return sorted(h for h, n in counts.items() if n > 1)


@contextlib.contextmanager
def postgres(keep: bool, name: str) -> Iterator[str]:
    """A throwaway Postgres named `name`, as its DSN; removed by its name unless `keep`."""
    port = _free_port()
    # Created, then started: a name another container holds fails the create and leaves that
    # container alone, and a failed start (a port taken since `_free_port`) leaves this one
    # for the `finally` to remove.
    subprocess.run(
        ["docker", "create", "--name", name, "-p", f"127.0.0.1:{port}:5432", *PG_OPTIONS]
        + ["-e", "POSTGRES_USER=loom", "-e", f"POSTGRES_PASSWORD={CH_PASSWORD}"]
        + ["-e", "POSTGRES_DB=loom", PG_IMAGE, *PG_SETTINGS],
        check=True,
        capture_output=True,
    )
    try:
        subprocess.run(["docker", "start", name], check=True, capture_output=True)
        # The image's init serves the socket alone first; TCP answers once it is done.
        ready = ["docker", "exec", name, "pg_isready", "-U", "loom", "-h", "127.0.0.1"]
        if _wait(lambda: subprocess.run(ready, capture_output=True).returncode == 0, 120) is None:
            raise RuntimeError("Postgres did not start")
        yield f"postgres://loom:{CH_PASSWORD}@127.0.0.1:{port}/loom"
    finally:
        if not keep:
            # `-v`: the image declares its data directory as an anonymous volume.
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
            # The least: a killed process's workers move to the other build sooner.
            LOOM_SUPERVISOR_LEASE_TTL_S="24",
            # A short insert bound, which a takeover's audit rows and an erasure wait out.
            LOOM_CH_TIMEOUT_WRITE_S="10",
        )
        return env

    def kill(self) -> None:
        """SIGKILL, as a replica that crashes: no stop hook runs, so its leases and claims
        stay until they run out. A process that already died is left to the checks."""
        if self.proc is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        self.proc = None

    def run(self, what: str, script: str, *args: str) -> Any:
        """The last line `script` prints, read as JSON: run in this build's tree with its
        stores. AssertionError naming `what` when it fails or runs past five minutes."""
        try:
            done = subprocess.run(
                [sys.executable, "-c", script, *args],
                cwd=self.tree,
                env=self.env(),
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as e:
            raise AssertionError(f"{self.name} {what} did not end in {e.timeout:.0f} s") from e
        if done.returncode != 0:
            raise AssertionError(f"{self.name} {what}: {done.stderr[-4000:]}")
        return json.loads(done.stdout.strip().splitlines()[-1])

    def census(self, org: str, scope_type: str, scope_value: str) -> dict[str, int]:
        """This build's residue census of the scope (`CENSUS`)."""
        return dict(self.run("census", CENSUS, org, scope_type, scope_value))

    def replay(self, point: datetime) -> dict[tuple[str, int], str]:
        """This build's replay of the redactions a ClickHouse restore to `point` lost
        (`REPLAY`): the outcome of each (memory_id, version) it read."""
        done = self.run("replay", REPLAY, point.isoformat())
        return {(mid, version): state for mid, version, state in done}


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
        # Twice: the build that takes the lane over is killed next, so each build takes over
        # from the other.
        self.kill_lane_holder()
        self.kill_lane_holder()
        self.erasures_across()
        self.redactions_across()
        return self.failures

    def other(self, build: PgServer) -> PgServer:
        return self.builds[1] if build is self.builds[0] else self.builds[0]

    def write(
        self, build: PgServer, ns: str, key: str, user: str = "gate", value: str | None = None
    ) -> tuple[str, str, str]:
        """The revision the build acknowledged: key, memory id, version."""
        if value is None:
            value = f"{key} as {build.name} wrote it, {uuid.uuid4().hex}"
        body = {
            "org": self.org,
            "namespace": ns,
            "agent": "gate",
            "user_id": user,
            "memory_key": key,
            "memory_type": "semantic",
            "value": value,
            "labels": [],  # content from outside Loom: a bot's write declares where it came from
        }
        # A writer of its own for each namespace: a bot's write that declares content from
        # outside Loom is refused once its run read another namespace.
        answer = build.call(mint(self.org, ns, subject=f"sa:gate-{ns}"), "memory.set", body)
        return key, str(answer.get("memory_id")), str(answer.get("version"))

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

    def published_once(self, ns: str, written: list[tuple[str, str, str]], what: str) -> None:
        """Each revision the builds acknowledged in `ns` (`written`) is in the journal and
        each key's head is its last write; ClickHouse holds every revision the journal
        holds, each head at its version, and each commit's audit row once."""
        self.check(self.settled(), f"{what}: every delivery settles")
        journal_rows = pg_rows(
            self.pg_dsn,
            "SELECT memory_id::text, version, payload->'audit'->>'row_hash' "
            "FROM loom.memory_journal WHERE org = $1 AND namespace = $2",
            self.org,
            ns,
        )
        head_rows = pg_rows(
            self.pg_dsn,
            "SELECT memory_key, memory_id::text, version FROM loom.memory_current "
            "WHERE org = $1 AND namespace = $2",
            self.org,
            ns,
        )
        params = {"org": self.org, "ns": ns}
        where = "org = {org:String} AND namespace = {ns:String}"

        def ch(query: str) -> set[tuple[str, ...]]:
            text = sql(self.ch_port, query + " FORMAT TSV", params)
            return {tuple(line.split("\t")) for line in text.splitlines()}

        versions = ch(
            f"SELECT toString(memory_id), version FROM loom.memory_versions WHERE {where}"
        )
        rows = ch(
            f"SELECT memory_key, toString(memory_id), version FROM loom.memory FINAL WHERE {where}"
        )
        audits = ch(
            "SELECT row_hash, count() FROM loom.audit_log "
            f"WHERE {where} AND row_hash != '' GROUP BY row_hash"
        )
        counts = {h: int(n) for h, n in audits}
        journal = {(mid, str(v)) for mid, v, _ in journal_rows}
        heads = {(k, mid, str(v)) for k, mid, v in head_rows}
        gone = lost(written, journal, heads, versions, rows)
        owed = {h for *_, h in journal_rows if h} - set(counts)
        published = f"{what}: {len(written)} writes, {len(journal)} revisions published {gone}"
        self.check(bool(written) and not gone, published)
        self.check(not owed, f"{what}: each commit's audit row landed {sorted(owed)}")
        self.check(not twice(counts), f"{what}: each audit row landed once {twice(counts)}")

    def commits_across(self) -> None:
        """Each build commits, and revises what the other committed."""
        print("commits through both builds")
        ns = "across"
        written = [
            self.write(build, ns, f"{build.name}-{i}") for build in self.builds for i in range(3)
        ]
        written += [self.write(build, ns, f"{self.other(build).name}-0") for build in self.builds]
        self.published_once(ns, written, "commits and revisions through both builds")

    def lane_holder(self) -> PgServer | None:
        live = (
            "SELECT holder FROM loom.leases "
            "WHERE name = $1 AND renewed_at + make_interval(secs => ttl_s) >= now()"
        )
        rows = pg_rows(self.pg_dsn, live, LANE)
        pid = holder_pid(rows[0][0]) if rows else 0
        return next((b for b in self.builds if b.proc and b.proc.pid == pid), None)

    def unsent(self) -> int:
        """How many deliveries of the org a publish started and did not settle. A settled
        one keeps its `held` flag until it is swept."""
        held = "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND held AND NOT settled"
        return int(pg_rows(self.pg_dsn, held, self.org)[0][0])

    def lane_sending(self) -> bool:
        """Whether a lane's insert into `loom.audit_log` runs: the lanes tag their
        statements `pg_lanes` (`server.memory.app.pg_lanes.TAG`), and the gate has one."""
        running = sql(
            self.ch_port,
            "SELECT count() FROM system.processes WHERE query_kind = 'Insert' "
            "AND positionCaseInsensitive(query, 'audit_log') > 0 "
            "AND startsWith(Settings['log_comment'], 'pg_lanes')",
        )
        return int(running) > 0

    @contextlib.contextmanager
    def held_audits(self) -> Iterator[None]:
        """Each insert into `loom.audit_log` held for HOLD_S, by a materialized view in a
        database of the gate's own, which runs in the insert."""
        sql(self.ch_port, "CREATE DATABASE mixed_gate")
        try:
            sql(self.ch_port, "CREATE TABLE mixed_gate.sink (s UInt8) ENGINE = Null")
            sql(
                self.ch_port,
                "CREATE MATERIALIZED VIEW mixed_gate.hold TO mixed_gate.sink "
                f"AS SELECT sleep({HOLD_S}) AS s FROM loom.audit_log",
            )
            yield
        finally:
            sql(self.ch_port, "DROP DATABASE mixed_gate SYNC")

    def kill_lane_holder(self) -> None:
        """The process holding the lane is killed while its pass's audit insert runs, and
        the other build takes the lane over."""
        victim = _wait(self.lane_holder, 60)
        if victim is None:
            self.check(False, "a process of either build holds the lane")
            return
        survivor = self.other(victim)
        ns = f"lane-{victim.name}"
        print(f"{victim.name}'s lane is killed mid-send; {survivor.name}'s takes over")
        with self.held_audits():
            written = [self.write(victim, ns, f"k{i}") for i in range(4)]
            sending = _wait(self.lane_sending, SEND_WAIT_S, 0.05)
            victim.kill()
            # Read after the kill: nothing settles a dead lane's claims until a takeover.
            unsent = self.unsent()
            self.check(bool(sending), f"{victim.name} is killed while a lane audit insert runs")
            self.check(unsent > 0, f"{victim.name}'s kill leaves deliveries unsettled ({unsent})")
            self.published_once(ns, written, f"after {victim.name}'s lane was killed")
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
                kept = self.kept(kept_ns)
                self.check(
                    kept == (1, 1, 1),
                    f"{tag}: the memory out of its scope stays (head, row, search document) {kept}",
                )

    def kept(self, ns: str) -> tuple[int, int, int]:
        """The `kept` memory of `ns`: its head in Postgres, and its row and search document
        in ClickHouse."""
        head = pg_rows(
            self.pg_dsn,
            "SELECT count(*) FROM loom.memory_current "
            "WHERE org = $1 AND namespace = $2 AND memory_key = 'kept'",
            self.org,
            ns,
        )[0][0]
        params = {"org": self.org, "ns": ns}
        where = (
            "org = {org:String} AND namespace = {ns:String} AND memory_key = 'kept' "
            "AND tombstoned_at IS NULL"
        )
        row, document = (
            int(sql(self.ch_port, f"SELECT count() FROM loom.{table} FINAL WHERE {where}", params))
            for table in ("memory", "memory_embeddings")
        )
        return int(head), row, document

    def redactions_across(self) -> None:
        """Each build redacts a version each build wrote, below a head the other build
        wrote. Then the namespace's rows of the RESTORED_TABLES go back to a copy taken
        before the redactions, and the replay of a restore, run in each build's tree, reads
        both builds' redactions and scrubs those rows again."""
        ns = "redact"
        print("each build redacts what both builds wrote; each build's replay after a restore")
        redactions: list[tuple[PgServer, str, int]] = []
        for writer in self.builds:
            for redactor in self.builds:
                key = f"{writer.name}-for-{redactor.name}"
                text = f"{SECRET} {uuid.uuid4().int % 10**6:06d}"
                _, memory_id, first = self.write(writer, ns, key, value=text)
                self.write(self.other(writer), ns, key)  # the live head, which is not redacted
                redactions.append((redactor, memory_id, int(first)))
        self.check(self.settled(), "every delivery settles before the redactions")
        with self.backup(ns) as restore:
            point = datetime.now(UTC)
            for redactor, memory_id, version in redactions:
                body = {
                    "org": self.org,
                    "memory_id": memory_id,
                    "version": str(version),
                    "reason": "leak",
                }
                answer = redactor.call(mint(self.org, ns), "memory.redact", body, timeout_s=ERASE_S)
                self.check(bool(answer.get("redacted")), f"{redactor.name} redacts v{version}")
            redacted = {(mid, version) for _, mid, version in redactions}
            recorded = pg_rows(
                self.pg_dsn,
                "SELECT memory_id::text, version FROM loom.memory_redactions "
                "WHERE org = $1 AND namespace = $2",
                self.org,
                ns,
            )
            unrecorded = sorted(redacted - set(recorded))
            self.check(not unrecorded, f"each redaction is recorded {unrecorded}")
            left = sorted(self.leaked(ns))
            self.check(
                not left,
                f"no row of loom.memory or loom.memory_versions holds a redacted text {left}",
            )
            for replayer in self.builds:
                restore()
                back = {(mid, v) for table, mid, v in self.leaked(ns) if table == "memory_versions"}
                differ = sorted(back ^ redacted)
                self.check(
                    not differ, f"the restore brings back each redacted version's text {differ}"
                )
                outcomes = replayer.replay(point)
                unreplayed = sorted(r for r in redacted if outcomes.get(r) != "redacted")
                self.check(
                    not unreplayed, f"{replayer.name}'s replay redacts each again {unreplayed}"
                )
                left = sorted(self.leaked(ns))
                self.check(
                    not left,
                    f"after {replayer.name}'s replay no row of loom.memory or "
                    f"loom.memory_versions holds it {left}",
                )

    @contextlib.contextmanager
    def backup(self, ns: str) -> Iterator[Callable[[], None]]:
        """A copy of the namespace's rows of the RESTORED_TABLES in a database of the gate's
        own; yields the restore, which puts the copy back in place of those rows."""
        params = {"org": self.org, "ns": ns}
        where = "org = {org:String} AND namespace = {ns:String}"
        sql(self.ch_port, "CREATE DATABASE IF NOT EXISTS mixed_gate")

        def restore() -> None:
            for table in RESTORED_TABLES:
                sql(self.ch_port, f"DELETE FROM loom.{table} WHERE {where}", params)
                sql(self.ch_port, f"INSERT INTO loom.{table} SELECT * FROM mixed_gate.{table}")

        try:
            for table in RESTORED_TABLES:
                sql(
                    self.ch_port,
                    f"CREATE TABLE mixed_gate.{table} ENGINE = MergeTree ORDER BY tuple() "
                    f"AS SELECT * FROM loom.{table} WHERE {where}",
                    params,
                )
            yield restore
        finally:
            sql(self.ch_port, "DROP DATABASE mixed_gate SYNC")

    def leaked(self, ns: str) -> set[tuple[str, str, int]]:
        """The namespace's rows of the RESTORED_TABLES whose value holds a redacted text, as
        (table, memory id, version)."""
        params = {"org": self.org, "ns": ns, "secret": SECRET}
        found: set[tuple[str, str, int]] = set()
        for table in RESTORED_TABLES:
            text = sql(
                self.ch_port,
                f"SELECT DISTINCT toString(memory_id), version FROM loom.{table} "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND position(value, {secret:String}) > 0 FORMAT TSV",
                params,
            )
            for line in text.splitlines():
                memory_id, version = line.split("\t")
                found.add((table, memory_id, int(version)))
        return found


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
    name = f"loom-mixed-pg-{os.getpid()}"
    failures: list[str] = []
    try:
        with contextlib.ExitStack() as stack:
            ch_port = stack.enter_context(
                clickhouse(args.keep, run_options=CH_OPTIONS, name=f"{name}-ch")
            )
            pg_dsn = stack.enter_context(postgres(args.keep, f"{name}-pg"))
            old = PgServer("base", base_tree(base, work / "base"), ch_port, work, pg_dsn)
            new = PgServer("head", ROOT, ch_port, work, pg_dsn)
            # Stopped before the stores are removed.
            stack.callback(new.stop)
            stack.callback(old.stop)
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
                for s in (old, new):
                    print(f"--- {s.name} log tail ---\n{s.tail()}")
                raise
    finally:
        if args.keep:
            print(f"kept: {name}-ch, {name}-pg and the logs in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    if failures:
        print(f"mixed-version Postgres gate: {len(failures)} failure(s)")
        return 1
    print("mixed-version Postgres gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
