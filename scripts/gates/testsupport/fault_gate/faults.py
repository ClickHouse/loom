"""The fault gate's steps: each step of schedule.timeline() is a method of Runner named
after it. A step that blocks (a container, a CLI) runs in a thread, so the workload's
loop keeps sending and recording while a fault holds.
"""

from __future__ import annotations

import asyncio
import os
import random
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from scripts.gates.testsupport.fault_gate import child, oracle, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    CH_PORTS,
    ROOT,
    Deployment,
    GateError,
    answers,
    wait_for,
)
from scripts.gates.testsupport.fault_gate.workload import Workload
from server.erasure.store import org_deletions

T = TypeVar("T")
# The guard text every publication insert carries (server/core/ch.py, start_guard).
PUBLICATION = b"rmt carry deadline"
QUIESCE_S = 600.0
CHURN = ("F2", "F3", "F8")
# The tables whose rows for an org are work still owed after the writers stop.
OWED = (
    "loom.memory_deliveries",
    "loom.knowledge_deliveries",
    "loom.content_deliveries",
    "loom.mirror_deliveries",
    "loom.summary_deliveries",
    "loom.memory_unconfirmed",
    "loom.memory_vector_stage",
)


class Runner:
    def __init__(self, d: Deployment, wl: Workload, seed: int) -> None:
        self.d = d
        self.wl = wl
        self.rng = random.Random(seed)
        self.report: dict[str, Any] = {"faults": {}, "oracles": [], "overruns": [], "setup": {}}
        self.marks: list[tuple[str, str, float]] = []
        self.deleted: set[str] = set()
        self.background: list[asyncio.Task[Any]] = []
        self.violations: list[oracle.Violation] = []
        self.sender: Any = None
        self.phase = ""
        # What one step leaves for a later one of its fault.
        self.t_kill = 0.0  # F1: the primary's kill
        self.point = ""  # F1b: the promoted node's replay point
        self.drops = 0  # F2: the responses dropped before the drop mode
        self.stopped = ""  # F3: the stopped sender
        self.stopped_at = 0.0
        self.killed = ""  # F5 and F4: the killed lease holder
        self.holder = ""  # F6: the delayed holder and its term
        self.term = 0
        self.killed_target = ""  # F4: the server running the erasures
        self.reclaim_from = 0.0

    async def blocking(self, call: Callable[..., T], *args: Any) -> T:
        return await asyncio.to_thread(call, *args)

    def fact(self, key: str, value: Any) -> None:
        phase = self.report["faults"].setdefault(self.phase, {})
        phase[key] = value

    # -- the phase loop ---------------------------------------------------------------------

    async def run_phase(self, phase: schedule.Phase) -> None:
        self.phase = phase.name
        # Namespace registrations and grants go on while publication is held or a replica
        # is lost, so the security mirrors meet those faults too.
        self.wl.churn = phase.name in CHURN
        start = time.monotonic()
        for step in phase.steps:
            wait = start + step.at_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if step.after:
                await getattr(self, f"until_{step.after}")()
            if step.opens:
                self.marks.append((step.opens, "open", time.time()))
            await getattr(self, step.name)(**step.args)
            if step.closes:
                self.marks.append((step.closes, "heal", time.time()))
        self.wl.churn = False
        took = (time.monotonic() - start) / 60
        self.report.setdefault("phases", {})[phase.name] = round(took, 2)
        if phase.budget_min and took > phase.budget_min:
            self.report["overruns"].append(f"{phase.name}: {took:.1f} min of {phase.budget_min}")

    # -- events -----------------------------------------------------------------------------

    async def until_held(self) -> None:
        end = time.monotonic() + 120
        while not any(s.ch and s.ch.held.is_set() for s in self.d.servers.values()):
            if time.monotonic() > end:
                raise GateError("F3: no publication insert was held in 120 s")
            await asyncio.sleep(0.05)

    async def until_delivery_pass(self) -> None:
        sql = "SELECT count(*) FROM loom.memory_deliveries WHERE held"
        for _ in range(300):  # a minute at most
            if await self.blocking(self.d.psql, self.d.primary, sql) != "0":
                break
            await asyncio.sleep(0.2)

    async def until_replica_answers(self) -> None:
        await self.blocking(lambda: wait_for(lambda: answers(CH_PORTS[1]), 300, "ch-2 back"))

    async def until_org_d_left_wait(self) -> None:
        sql = f"SELECT step FROM loom.org_deletions WHERE org = '{schedule.ORGS[3]}'"
        end = time.monotonic() + 1800
        waiting = ("", org_deletions.WAIT)  # no record yet, or in its stop wait
        while (step := await self.blocking(self.d.psql, self.d.primary, sql)) in waiting:
            if time.monotonic() > end:
                raise GateError(f"F4: org D's deletion still at {step or 'no row'} after 30 min")
            await asyncio.sleep(10)

    # -- workload ---------------------------------------------------------------------------

    async def preload(
        self, memories: int = 100_000, chunks: int = 20_000, turns: int = 800
    ) -> None:
        def meet(plan: list[dict[str, Any]]) -> list[str]:
            return list(self.d.child("meetings", {"meetings": plan}))

        self.report["preload"] = await self.wl.preload(memories, chunks, turns, meet)

    async def workload_start(self) -> None:
        self.wl.start()

    async def pause(self) -> None:
        """A step that only lets the time before it pass (`at_s`) with the workload on."""

    async def erase_during(self, fault: str) -> None:
        for scope_type, (org, value) in schedule.during_scopes(fault).items():
            self._erase(scope_type, org, value)

    def _erase(
        self,
        scope_type: str,
        org: str,
        value: str,
        *,
        contended: bool = False,
        server: str | None = None,
    ) -> None:
        meetings = tuple(self.wl.meetings.get(org, ())) if scope_type == "speaker" else ()
        task = asyncio.create_task(
            self.wl.erase(
                scope_type, org, value, contended=contended, server=server, meetings=meetings
            )
        )
        self.background.append(task)

    # -- F1: Postgres failover --------------------------------------------------------------

    async def kill_primary(self) -> None:
        self.t_kill = time.monotonic()
        await self.blocking(self.d.kill_primary)

    async def promote(self) -> None:
        await self.blocking(self.d.promote)

    async def switch_pg(self) -> None:
        await self.blocking(self.d.switch_pg)
        self.fact("promote_and_switch_s", round(time.monotonic() - self.t_kill, 1))

    async def rebuild_standby(self) -> None:
        self.fact("rebuild_s", round(await self.blocking(self.d.rebuild_standby), 1))

    async def stop_loom(self) -> None:
        start = time.monotonic()
        for name in self.d.servers:
            await self.blocking(self.d.stop_server, name)
        self.fact("stop_s", round(time.monotonic() - start, 1))

    async def wait_two_terms(self) -> None:
        await asyncio.sleep(2 * schedule.LEASE_TTL_S)
        self.fact("two_term_wait_s", 2 * schedule.LEASE_TTL_S)

    async def read_replay_point(self) -> None:
        sql = (
            "SELECT to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'UTC', "
            '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')'
        )
        self.point = await self.blocking(self.d.psql, self.d.primary, sql)
        if not self.point:
            raise GateError("F1b: the promoted node has no replay point")

    async def reconcile(self) -> None:
        start = time.monotonic()
        args = ("reconcile", "--restored", "postgres", "--point", self.point)
        await self.blocking(lambda: self.d.loom(*args, timeout=900))
        await self.blocking(lambda: self.d.loom(*args, "--apply", timeout=900))
        self.fact("reconcile_s", round(time.monotonic() - start, 1))

    async def start_loom(self) -> None:
        start = time.monotonic()
        for name in self.d.servers:
            await self.blocking(self.d.start_server, name)
        self.fact("start_s", round(time.monotonic() - start, 1))

    # -- F2: publication insert outage and late landing -------------------------------------

    def _ch_proxies(self) -> list[Any]:
        return [s.ch for s in self.d.servers.values() if s.ch is not None]

    async def ch_delay(self, match: str, delay_s: float) -> None:
        for p in self._ch_proxies():
            self.d.proxies.set(p, "delay", match=match.encode(), delay_s=delay_s)

    async def ch_pass(self) -> None:
        for p in self._ch_proxies():
            self.d.proxies.set(p, "pass", match=b"")

    async def wait_holds_released(self, delay_s: float) -> None:
        await asyncio.sleep(delay_s + 2)
        self.fact(f"held_{int(delay_s)}s", sum(p.delayed for p in self._ch_proxies()))

    async def drop_delivery_insert(self) -> None:
        self.drops = sum(p.drops for p in self._ch_proxies())
        for p in self._ch_proxies():
            self.d.proxies.set(p, "drop_response", match=PUBLICATION)

    async def wait_dropped(self) -> None:
        for _ in range(600):  # a minute at most
            if sum(p.drops for p in self._ch_proxies()) != self.drops:
                break
            await asyncio.sleep(0.1)
        await self.ch_pass()

    async def check_late_sends(self) -> None:
        """No publication insert that started after its deadline wrote a row: the deadline
        is a literal in the guarded statement's text."""
        sql = (
            "SELECT count() FROM (SELECT toInt64OrZero(extract(query,"
            " 'toUnixTimestamp64Milli\\\\(now64\\\\(3\\\\)\\\\) > (\\\\d+)')) AS deadline_ms,"
            " toUnixTimestamp64Milli(query_start_time_microseconds) AS start_ms"
            " FROM system.query_log WHERE type = 'QueryFinish' AND written_rows > 0"
            " AND event_date >= yesterday() AND query LIKE '%rmt carry deadline%')"
            " WHERE deadline_ms > 0 AND start_ms > deadline_ms"
        )
        for replica in (1, 2):
            self.d.ch_command(replica, "SYSTEM FLUSH LOGS query_log")
            [(late,)] = self.d.ch_query(replica, sql)
            self.fact(f"late_sends_replica_{replica}", int(late))
            if late:
                self.violations.append(
                    oracle.Violation(
                        "F2",
                        f"replica {replica}",
                        f"{late} publication inserts landed past their deadline",
                    )
                )

    # -- F3: duplicate delivery -------------------------------------------------------------

    async def hold_publication_response(self) -> None:
        for p in self._ch_proxies():
            self.d.proxies.set(p, "hold", match=PUBLICATION, hold_s=2 * schedule.LANE_TTL_S + 10)

    async def stop_sender(self) -> None:
        sender = next(n for n, s in self.d.servers.items() if s.ch and s.ch.held.is_set())
        for s in self.d.servers.values():
            if s.name != sender and s.ch is not None:
                self.d.proxies.set(s.ch, "pass", match=b"")
        self.stopped = sender
        proc = self.d.servers[sender].proc
        assert proc is not None
        proc.signal(signal.SIGSTOP)
        self.stopped_at = time.monotonic()
        self.fact("sender", sender)

    async def cont_sender(self, stopped_s: float) -> None:
        """The sender resumed `stopped_s` after it stopped, past its lane slot's TTL."""
        await asyncio.sleep(max(0.0, self.stopped_at + stopped_s - time.monotonic()))
        proc = self.d.servers[self.stopped].proc
        assert proc is not None
        proc.signal(signal.SIGCONT)
        await asyncio.sleep(2 * schedule.LANE_TTL_S)
        await self.ch_pass()

    # -- F5: process loss -------------------------------------------------------------------

    async def bulk_burst(self) -> None:
        for org in schedule.ORGS[:3]:
            for n in range(20):
                keys = [f"burst-{n}-{i}" for i in range(50)]
                self.background.append(
                    asyncio.create_task(
                        self.wl.bulk_set(org, schedule.NAMESPACES[1], keys, server="A")
                    )
                )

    async def kill_web_worker(self, worker: int) -> None:
        a = self.d.servers["A"]
        assert a.proc is not None
        # uvicorn spawns each web worker through multiprocessing; other children of the
        # group, such as multiprocessing's resource tracker, are not web workers.
        children = sorted(p for p in a.proc.members() if p != a.proc.pgid and _web_worker(p))
        if not children:
            raise GateError("F5: server A has no web worker")
        os.kill(children[worker % len(children)], signal.SIGKILL)

    async def restart_server_a(self) -> None:
        await self.blocking(self.d.restart_server, "A")

    async def kill_holder(self) -> None:
        holder = await self.blocking(self.d.holder)
        if not holder:
            raise GateError(f"{self.phase}: no server holds the workers lease")
        self.killed = holder
        for e in self.wl.ledger.erasures:
            if e.contended and e.t_stop is None:
                e.t_stop = time.time()
        await self.blocking(self.d.kill_server, holder)
        self.fact("killed", holder)

    async def restart_killed(self) -> None:
        await self.blocking(self.d.restart_server, self.killed)

    # -- F6: lease takeover -----------------------------------------------------------------

    async def pg_delay_holder(self, delay_s: float) -> None:
        self.holder = await self.blocking(self.d.holder)
        if not self.holder:
            raise GateError("F6: no server holds the workers lease")
        self.term = await self.blocking(self.d.lease_token)
        proxy = self.d.servers[self.holder].pg
        assert proxy is not None
        proxy.released.clear()
        self.d.proxies.set(proxy, "delay", match=b"", delay_s=delay_s)

    async def stop_holder(self) -> None:
        proc = self.d.servers[self.holder].proc
        assert proc is not None
        proc.signal(signal.SIGSTOP)

    async def wait_new_term(self) -> None:
        end = time.monotonic() + 4 * schedule.LEASE_TTL_S
        while await self.blocking(self.d.lease_token) == self.term:
            if time.monotonic() > end:
                raise GateError("F6: no new workers-lease term")
            await asyncio.sleep(1)
        self.fact("new_holder", await self.blocking(self.d.holder))

    async def pg_pass_holder(self) -> None:
        proxy = self.d.servers[self.holder].pg
        assert proxy is not None
        self.d.proxies.set(proxy, "pass", match=b"")

    async def cont_holder(self) -> None:
        proc = self.d.servers[self.holder].proc
        assert proc is not None
        proc.signal(signal.SIGCONT)
        # Each held statement goes upstream its hold after its arrival.
        await asyncio.sleep(2 * schedule.LEASE_TTL_S + 5)

    async def check_stale_term_writes(self) -> None:
        proxy = self.d.servers[self.holder].pg
        assert proxy is not None
        released = [oracle.Released(text, outcome) for text, outcome in proxy.released]
        self.fact("released", len(released))
        report = oracle.Report()
        oracle.stale_term_writes(released, report)
        self.violations += report.violations

    # -- F7: embedder outage ----------------------------------------------------------------

    async def embedder_down(self) -> None:
        self.d.embedder.mode = "down"

    async def embedder_slow(self) -> None:
        self.d.embedder.mode = "slow"

    async def embedder_ok(self) -> None:
        self.d.embedder.mode = "ok"

    # -- F8: ClickHouse loss ----------------------------------------------------------------

    async def kill_replica(self, replica: int) -> None:
        await self.blocking(self.d.kill_replica, replica)

    async def switch_b_to_ch1(self) -> None:
        b = self.d.servers["B"]
        assert b.ch is not None
        self.d.proxies.switch(b.ch, "127.0.0.1", CH_PORTS[0])

    async def start_replica(self, replica: int) -> None:
        await self.blocking(self.d.start_replica, replica)

    async def switch_b_back(self) -> None:
        b = self.d.servers["B"]
        assert b.ch is not None
        self.d.proxies.switch(b.ch, "127.0.0.1", CH_PORTS[1])
        orgs = ", ".join(f"'{o}'" for o in schedule.ORGS)
        sql = f"SELECT count(*) FROM loom.memory_unconfirmed WHERE org IN ({orgs})"
        self.fact("markers_at_heal", await self.blocking(self.d.psql, self.d.primary, sql))

    async def kill_both_replicas(self) -> None:
        for replica in (1, 2):
            await self.blocking(self.d.kill_replica, replica)

    async def start_both_replicas(self) -> None:
        for replica in (1, 2):
            await self.blocking(self.d.start_replica, replica)
        await self.blocking(
            lambda: wait_for(lambda: all(answers(p) for p in CH_PORTS), 300, "both replicas")
        )

    # -- the leakage file -------------------------------------------------------------------

    async def restart_bc(self, workers: str) -> None:
        """B and C restarted with `workers`. While no process runs workers, the mirror
        sender holds the security mirrors' senders, as in the tenant-isolation job."""
        if workers == "off":
            self.sender = self.d.start_mirror_sender()
        for name in ("B", "C"):
            await self.blocking(lambda n=name: self.d.restart_server(n, workers=workers))
        if workers != "off" and self.sender is not None:
            await self.blocking(self.sender.stop)
            self.sender = None

    async def leakage(self) -> None:
        """tests/integration/test_cross_principal_leakage.py whole against server A, where
        a skip fails the run as a failure does."""
        a = self.d.servers["A"]
        env = {
            **self.d.server_env(a),
            "LOOM_BASE_URL": a.url,
            "LOOM_CH_PORT": str(CH_PORTS[0]),
            "LOOM_PG_DSN": self.d.pg_dsn(),
        }
        argv = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "tests._no_skips",
            "tests/integration/test_cross_principal_leakage.py",
        ]
        log = self.d.logs / "leakage.log"
        with log.open("w") as out:
            code = await self.blocking(
                lambda: (
                    subprocess.run(
                        argv, env=env, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, timeout=1800
                    ).returncode
                )
            )
        self.fact("exit", code)
        if code:
            self.violations.append(
                oracle.Violation(
                    "I3", "test_cross_principal_leakage.py", f"exited {code}; see logs/leakage.log"
                )
            )

    # -- F4: concurrent erasure, last -------------------------------------------------------

    async def registry_required(self) -> None:
        await self.blocking(lambda: self.d.loom("settings", "set", "org_registry_required", "true"))
        sql = (
            "SELECT count(*) FROM loom.org_registry_state"
            " WHERE required_at IS NOT NULL AND backfilled_at IS NOT NULL"
        )
        await self.blocking(
            lambda: wait_for(
                lambda: self.d.psql(self.d.primary, sql) not in ("", "0"),
                600,
                "the required registry",
            )
        )

    async def wait_holder(self) -> None:
        await self.blocking(
            lambda: wait_for(lambda: bool(self.d.holder()), 300, "a workers-lease holder")
        )

    async def suspend_and_delete_d(self) -> None:
        org = schedule.ORGS[3]
        url = self.d.servers["A"].url
        got = await self.wl.client.call(
            url, "org.get", {"name": org}, org=schedule.ADMIN_ORG, admin=True
        )
        version = int((got.body or {}).get("version") or 0)
        a = await self.wl.client.call(
            url,
            "org.update",
            {"name": org, "version": version, "state": "suspended"},
            org=schedule.ADMIN_ORG,
            admin=True,
        )
        if a.status != 200:
            raise GateError(f"F4: org.update suspended answered {a.status} {a.code}")
        self.wl.stopped_orgs.add(org)
        a = await self.wl.client.call(
            url, "org.delete", {"name": org}, org=schedule.ADMIN_ORG, admin=True
        )
        if a.status != 200:
            raise GateError(f"F4: org.delete answered {a.status} {a.code}")
        self.deleted.add(org)

    async def erase_f4(self) -> None:
        holder = await self.blocking(self.d.holder)
        for scope_type, org, value, contended in schedule.F4_SCOPES:
            self._erase(scope_type, org, value, contended=contended, server=holder)
        self.killed_target = holder

    async def cut_erasure_statement(self) -> None:
        proxy = self.d.servers[self.killed_target].ch
        assert proxy is not None
        before = proxy.cuts
        self.d.proxies.set(proxy, "cut", match=b"DELETE FROM")
        for _ in range(150):  # 15 s at most
            if proxy.cuts != before:
                break
            await asyncio.sleep(0.1)
        self.d.proxies.set(proxy, "pass", match=b"")
        self.fact("cut", proxy.cuts - before)

    async def restart_bc_reclaim(self) -> None:
        self.d.plan_env["LOOM_ERASURE_RECLAIM_ENABLED"] = "true"
        self.reclaim_from = time.time()
        for name in ("B", "C"):
            await self.blocking(self.d.restart_server, name)

    async def wait_f4_done(self) -> None:
        """Every erasure completed, org D deleted, each owed retirement done and a compaction
        pass through its tables since B and C restarted; or org D's deletion ended short of
        `done`, an I2 violation."""
        org = schedule.ORGS[3]
        end = time.monotonic() + 3000
        while True:
            pending = [e for e in self.wl.ledger.erasures if e.state == "in_progress"]
            step = await self.blocking(
                self.d.psql,
                self.d.primary,
                f"SELECT step FROM loom.org_deletions WHERE org = '{org}'",
            )
            owed = await self.blocking(
                self.d.psql,
                self.d.primary,
                "SELECT count(*) FROM loom.content_key_retirements WHERE owed_since IS NOT NULL",
            )
            [(passes,)] = await self.blocking(
                self.d.ch_query,
                1,
                "SELECT count() FROM loom.worker_status WHERE worker = 'erasure_reclaim'"
                " AND status IN ('ok', 'idle')"
                f" AND pass_finished > toDateTime({int(self.reclaim_from)})",
            )
            if not pending and step == org_deletions.DONE and owed == "0" and passes:
                break
            if step in (org_deletions.STUCK, org_deletions.CANCELLED):
                # A defect the gate found, not a harness failure: the run goes on to its
                # quiesce and oracle. Nothing re-activates org D, so `cancelled` is one too.
                self.violations.append(oracle.Violation("I2", "org D deletion", f"ended {step}"))
                break
            if time.monotonic() > end:
                raise GateError(
                    f"F4 not done: {len(pending)} erasures open, org D at {step}, "
                    f"{owed} retirements owed, {passes} compaction passes"
                )
            await asyncio.sleep(15)
        record = await self.blocking(
            self.d.psql,
            self.d.primary,
            f"SELECT d_s, stop_from FROM loom.org_deletions WHERE org = '{org}'",
        )
        self.fact(
            "deletion",
            {
                "S": schedule.GATE_ENV["LOOM_JWT_REVOCATION_MAX_STALE_SECONDS"],
                "D_and_stop_from": record,
            },
        )

    # -- quiesce and the oracle -------------------------------------------------------------

    async def quiesce(self) -> None:
        await self.wl.stop()
        start = time.monotonic()
        orgs = ", ".join(f"'{o}'" for o in schedule.ORGS)
        counts = " + ".join(f"(SELECT count(*) FROM {t} WHERE org IN ({orgs}))" for t in OWED)
        while True:
            owed = await self.blocking(self.d.psql, self.d.primary, f"SELECT {counts}")
            open_sagas = [t for t in self.background if not t.done()]
            if owed == "0" and not open_sagas:
                break
            if time.monotonic() - start > QUIESCE_S:
                self.violations.append(
                    oracle.Violation(
                        "quiesce",
                        self.phase,
                        f"{owed} rows owed and {len(open_sagas)} erasures open after 10 min",
                    )
                )
                break
            await asyncio.sleep(5)
        for t in self.background:
            if t.done() and t.exception():
                self.violations.append(
                    oracle.Violation("setup", self.phase, f"erasure: {t.exception()!r}")
                )
        # Each finished task reported once; a later quiesce reports only its own.
        self.background = [t for t in self.background if not t.done()]
        self.fact("drain_s", round(time.monotonic() - start, 1))

    async def oracle(self) -> None:
        wl = self.wl
        readback, docs = await wl.readback(self.deleted)
        covered = {
            w.sentinel
            for w in wl.ledger.writes
            for e in wl.ledger.erasures
            if w.sentinel and e.covers(w)
        }
        payload = {
            "orgs": list(schedule.ORGS),
            "deleted": sorted(self.deleted),
            "watched": sorted(covered),
            "erasures": [
                {
                    "id": e.id,
                    "scope_type": e.scope_type,
                    "org": e.org,
                    "value": e.value,
                    "contended": e.contended,
                }
                for e in wl.ledger.erasures
            ],
            "ch_ports": list(CH_PORTS),
        }
        snap = child.load(await self.blocking(self.d.child, "snapshot", payload))
        for e in wl.ledger.erasures:
            if e.contended or e.scope_type == "speaker":
                snap.residue[f"census of erasure {e.id}"] = {t: n for t, n in e.census.items() if n}
        report = oracle.judge(
            wl.ledger.writes,
            wl.ledger.reads,
            wl.ledger.erasures,
            readback,
            docs,
            snap,
            self.deleted,
        )
        marks = [t for _, _, t in self.marks]
        for line in await wl.visibility(marks, self.deleted):
            report.add("I1", "search", line)
        report.violations = self.violations + report.violations
        self.violations = []
        self.report["oracles"].append(
            {
                "phase": self.phase,
                "violations": [str(v) for v in report.violations],
                "derived": report.derived,
                "markers": snap.markers,
            }
        )


def _web_worker(pid: int) -> bool:
    try:
        return b"spawn_main" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def stop_times(marks: list[tuple[str, str, float]], writes: list[oracle.Write]) -> dict[str, Any]:
    """Per fault: the stop time (the first write refused while it held to the first one
    acknowledged after its heal, before the next fault opened) and the 5xx answers by code
    while it held."""
    out: dict[str, Any] = {}
    opened = {f: t for f, kind, t in marks if kind == "open"}
    for fault, kind, healed in marks:
        if kind != "heal" or fault not in opened:
            continue
        start = opened[fault]
        until = min((t for _, k, t in marks if k == "open" and t > healed), default=float("inf"))
        held = [w for w in writes if start <= w.sent <= healed]
        refused = [w.answered for w in held if w.unknown()]
        resumed = [w.answered for w in writes if healed <= w.sent < until and w.acknowledged()]
        codes: dict[str, int] = {}
        for w in held:
            if w.status >= 500:
                codes[w.code or str(w.status)] = codes.get(w.code or str(w.status), 0) + 1
        stop = max(0.0, min(resumed) - min(refused)) if refused and resumed else 0.0
        out[fault] = {"stop_s": round(stop, 1), "5xx": codes}
    return out


def write_artifact(path: Path, runner: Runner) -> None:
    import json

    path.write_text(json.dumps(runner.report, indent=2, default=str))
