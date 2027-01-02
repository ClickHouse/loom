"""The fault gate's steps: each step of schedule.timeline() is a method of Runner named
after it. A step that blocks (a container, a CLI) runs in a thread, so the workload's
loop keeps sending and recording while a fault holds. A step that reads a store asks the
deployment, which answers for its profile.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from scripts.gates.testsupport.fault_gate import child, cold_reads, oracle, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    CH_PORTS,
    ContentDeployment,
    Deployment,
    GateError,
    PostgresDeployment,
    Proc,
    ReplicatedDeployment,
    answers,
    wait_for,
)
from scripts.gates.testsupport.fault_gate.workload import (
    RESEND_S,
    TAKEN_S,
    TIMEOUT_S,
    Workload,
)
from server.cli.journal_replay import PG_JOURNAL_RESTORED
from server.cli.restore_report import text_path
from server.core.errors import error_class
from server.erasure.store import org_deletions

T = TypeVar("T")
# The start guard's text (server/core/ch.py, start_guard), which a guarded insert carries:
# a publication insert under the Postgres authority, a leased insert of the write fence
# under ClickHouse-only.
GUARDED = b"rmt carry deadline"
QUIESCE_S = 600.0
CHURN = ("F2", "F3", "F8")
# How long a replica started again may take to catch up before the run fails.
CATCH_UP_S = 300.0
DELIVERIES_HELD = "SELECT count(*) FROM loom.memory_deliveries WHERE held"


class Runner:
    def __init__(self, d: Deployment, wl: Workload, seed: int) -> None:
        self.d = d
        self.wl = wl
        self.seed = seed
        self.rng = random.Random(seed)
        self.report: dict[str, Any] = {
            "faults": {},
            "oracles": [],
            "overruns": [],
            "setup": {},
            "unproven": [],
        }
        self.marks: list[tuple[str, str, float]] = []
        # When a fault's outage ended, where that is before its heal (Step.restores).
        self.restored: dict[str, float] = {}
        self.deleted: set[str] = set()
        self.background: list[asyncio.Task[Any]] = []
        self.bursts = 0
        self.violations: list[oracle.Violation] = []
        # I4's spans in which a content shard's search service may read a scanned part cold.
        self.windows: list[cold_reads.Window] = []
        self.sender: Any = None
        self.workers_before: dict[str, str] = {}  # the leakage file: each server's workers
        self.phase = ""
        # The ledger's erasures before this phase's.
        self.erasures_from = 0
        # What one step leaves for a later one of its fault.
        self.t_kill = 0.0  # F1: the primary's kill
        self.point = ""  # F1b: the promoted node's replay point
        self.drops = 0  # F2: the responses dropped before the drop mode
        self.stopped = ""  # F3: the stopped sender
        self.stopped_at = 0.0
        self.killed = ""  # F5 and F4: the server killed, for `restart_killed`
        # F6: the holder, its term, the store its lease lives in and its proxy's count of
        # held requests before the fault.
        self.holder = ""
        self.term = ""
        self.lease_store = "pg"
        self.delayed = 0
        self.killed_target = ""  # F4: the server running the erasures
        self.reclaim_from = 0.0
        # The workers lease's term: the gate's own locally, the cell's at a hosted rung.
        self.lease_ttl_s = schedule.LEASE_TTL_S

    async def blocking(self, call: Callable[..., T], *args: Any) -> T:
        return await asyncio.to_thread(call, *args)

    def _pg(self) -> PostgresDeployment:
        """The deployment of a step only the Postgres profile runs."""
        assert isinstance(self.d, PostgresDeployment), self.d.profile
        return self.d

    def _replicated(self) -> ReplicatedDeployment:
        """The deployment of a step that acts on the two ClickHouse replicas."""
        assert isinstance(self.d, ReplicatedDeployment), self.d.profile
        return self.d

    def fact(self, key: str, value: Any) -> None:
        phase = self.report["faults"].setdefault(self.phase, {})
        phase[key] = value

    # -- the phase loop ---------------------------------------------------------------------

    async def run_phase(self, phase: schedule.Phase) -> None:
        self.phase = self.wl.phase = phase.name
        self.erasures_from = len(self.wl.ledger.erasures)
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
                await self.opened(step.opens)
            if step.restores:
                self.restored[step.restores] = time.time()
            await getattr(self, step.name)(**step.args)
            if step.closes:
                self.marks.append((step.closes, "heal", time.time()))
                await self.healed(step.closes)
        self.wl.churn = False
        took = (time.monotonic() - start) / 60
        self.report.setdefault("phases", {})[phase.name] = round(took, 2)
        if phase.budget_min and took > phase.budget_min:
            self.report["overruns"].append(f"{phase.name}: {took:.1f} min of {phase.budget_min}")

    def judge_faults(self) -> None:
        """Once the run ended: what its faults did not test goes in the report."""
        found = unproven(self.marks, self.restored, self.wl.ledger.writes, self.wl.judged)
        self.report["unproven"] += found

    def exit_code(self) -> int:
        """The finished run's exit code: 1 for a violation, a phase past its budget or an
        `unproven` entry."""
        violations = any(o["violations"] for o in self.report["oracles"])
        return int(bool(violations or self.report["overruns"] or self.report["unproven"]))

    async def opened(self, fault: str) -> None:
        """Called as `fault` opens, before the step that starts it."""

    async def healed(self, fault: str) -> None:
        """Called once the step that heals `fault` ended."""

    # -- events -----------------------------------------------------------------------------

    async def until_held(self) -> None:
        end = time.monotonic() + schedule.HELD_S
        while not any(s.ch and s.ch.held.is_set() for s in self.d.servers.values()):
            if time.monotonic() > end:
                raise GateError(f"F3: no publication insert was held in {schedule.HELD_S:.0f} s")
            await asyncio.sleep(0.05)

    def _deliveries_held(self) -> int:
        pg = self._pg()
        return int(pg.psql(pg.primary, DELIVERIES_HELD) or 0)

    async def until_delivery_pass(self) -> None:
        """A delivery is held, for a minute at most; the report says whether one was."""
        end = time.monotonic() + 60
        while not (held := await self.blocking(self._deliveries_held) > 0):
            if time.monotonic() > end:
                break
            await asyncio.sleep(0.2)
        self.fact("delivery_held_at_kill", held)

    async def until_replica_answers(self) -> None:
        await self.blocking(lambda: wait_for(lambda: answers(CH_PORTS[1]), 300, "ch-2 back"))

    async def until_sagas_registered(self) -> None:
        """Each erasure this phase sent has its saga row, so a kill now cuts a saga, not a
        request that no server registered; the oracle reports one refused. Their
        states go in the report: Lite's kill follows by the length of a burst, in which one
        can end."""
        self.fact("sagas_before_kill", await self._registered_sagas())

    async def _registered_sagas(self) -> dict[str, str]:
        """The status of each saga this phase asked for, by scope type, once all have one, or
        until a request that no server took is `refused` (`Workload.erase`): the wait for the
        writes in flight before it, its last send and its last list read may each take
        TIMEOUT_S."""
        bound = TAKEN_S + RESEND_S + 3 * TIMEOUT_S + 10
        end = time.monotonic() + bound
        while True:
            erasures = self.wl.ledger.erasures[self.erasures_from :]
            sent = [e for e in erasures if e.state != "refused"]
            states = [await self.wl.saga_status(e) or "" for e in sent]
            if erasures and all(states):
                return {e.scope_type: s for e, s in zip(sent, states, strict=True)}
            if time.monotonic() > end:
                missing = f"{states.count('')} of {len(sent)}"
                raise GateError(f"{self.phase}: {missing} sagas not registered in {bound:.0f} s")
            await asyncio.sleep(0.2)

    async def until_org_d_left_wait(self) -> None:
        org = schedule.ORGS[3]
        end = time.monotonic() + schedule.ORG_D_WAIT_S
        waiting = ("", org_deletions.WAIT)  # no record yet, or in its stop wait
        while (step := await self.blocking(self.d.org_deletion_step, org)) in waiting:
            if time.monotonic() > end:
                minutes = schedule.ORG_D_WAIT_S // 60
                raise GateError(
                    f"F4: org D's deletion still at {step or 'no row'} after {minutes} min"
                )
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
            self._erase(scope_type, self.wl.org(org), value)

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
        await self.blocking(self._pg().kill_primary)

    async def promote(self) -> None:
        await self.blocking(self._pg().promote)

    async def switch_pg(self) -> None:
        await self.blocking(self._pg().switch_pg)
        self.fact("promote_and_switch_s", round(time.monotonic() - self.t_kill, 1))

    async def rebuild_standby(self) -> None:
        self.fact("rebuild_s", round(await self.blocking(self._pg().rebuild_standby), 1))

    async def stop_loom(self) -> None:
        start = time.monotonic()
        for name in self.d.servers:
            await self.blocking(self.d.stop_server, name)
        self.fact("stop_s", round(time.monotonic() - start, 1))

    async def wait_two_terms(self) -> None:
        await asyncio.sleep(2 * self.lease_ttl_s)
        self.fact("two_term_wait_s", 2 * self.lease_ttl_s)

    async def read_replay_point(self) -> None:
        sql = (
            "SELECT to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'UTC', "
            '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')'
        )
        pg = self._pg()
        self.point = await self.blocking(pg.psql, pg.primary, sql)
        if not self.point:
            raise GateError("F1b: the promoted node has no replay point")

    async def reconcile(self) -> None:
        """The dry run, then the apply. The deployment keeps its governance journal in the
        Postgres that failed over, so a reconcile that passed says it cannot show which
        removals the failover lost, and exits 3. The oracle judges the removals itself, but
        for a deleted key a later write set again. Any other reason fails the run."""
        start = time.monotonic()
        for mode, flags in (("dry-run", ()), ("apply", ("--apply",))):
            report = self.d.out / f"reconcile-{mode}.json"
            for old in (report, text_path(report)):
                old.unlink(missing_ok=True)  # an earlier run's, which the command refuses
            args = ("--restored", "postgres", "--point", self.point, "--report", str(report))
            await self.blocking(
                functools.partial(
                    self.d.loom, "reconcile", *args, *flags, timeout=900, passes=(0, 3)
                )
            )
            reasons = json.loads(report.read_text())["recovery_target_reasons"]
            if other := [r for r in reasons if r != PG_JOURNAL_RESTORED]:
                raise GateError(f"F1b: the reconcile's {mode} missed the recovery target: {other}")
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

    async def drop_guarded_insert(self) -> None:
        """The response to the next guarded insert dropped, so its sender retries it."""
        self.drops = self._drops()
        for p in self._ch_proxies():
            self.d.proxies.set(p, "drop_response", match=GUARDED)

    async def wait_dropped(self) -> None:
        for _ in range(600):  # a minute at most
            if self._drops() != self.drops:
                break
            await asyncio.sleep(0.1)
        else:
            self.report["unproven"].append("F2.drop: no guarded insert met it in a minute")
        await self.ch_pass()

    async def wait_judged(self, fault: str) -> None:
        """Until a read owed an acknowledged version that `fault` does not erase, a minute at
        most: Lite's one process dies soon after the readers start, and none answers after
        it, so the few reads before the kill are the run's. A run without one is reported
        (`unproven`)."""
        for _ in range(600):
            if self.wl.judged_beside(fault):
                return
            await asyncio.sleep(0.1)

    def _drops(self) -> int:
        return sum(p.drops for p in self._ch_proxies())

    async def check_late_sends(self) -> None:
        """No guarded insert (a publication insert, or under ClickHouse-only a leased one)
        that started after its deadline wrote a row: the deadline is a literal in the
        statement's text."""
        sql = (
            "SELECT count() FROM (SELECT toInt64OrZero(extract(query,"
            " 'toUnixTimestamp64Milli\\\\(now64\\\\(3\\\\)\\\\) > (\\\\d+)')) AS deadline_ms,"
            " toUnixTimestamp64Milli(query_start_time_microseconds) AS start_ms"
            " FROM system.query_log WHERE type = 'QueryFinish' AND written_rows > 0"
            " AND event_date >= yesterday() AND query LIKE '%rmt carry deadline%')"
            " WHERE deadline_ms > 0 AND start_ms > deadline_ms"
        )
        d = self._replicated()
        for replica in (1, 2):
            await self.blocking(d.ch_command, replica, "SYSTEM FLUSH LOGS query_log")
            [(late,)] = await self.blocking(d.ch_query, replica, sql)
            self.fact(f"late_sends_replica_{replica}", int(late))
            if late:
                self.violations.append(
                    oracle.Violation(
                        "F2",
                        f"replica {replica}",
                        f"{late} guarded inserts landed past their deadline",
                    )
                )

    # -- F3: duplicate delivery -------------------------------------------------------------

    async def hold_publication_response(self) -> None:
        for p in self._ch_proxies():
            self.d.proxies.set(p, "hold", match=GUARDED, hold_s=2 * schedule.LANE_TTL_S + 10)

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

    async def bulk_burst(
        self, calls: int = 20, entries: int = 50, server: str = "A", spread_s: float = 0.0
    ) -> None:
        """`calls` memory.bulk_set calls of `entries` keys in each of three orgs to `server`,
        over the namespaces in turn: calls to one wait for each other under the Postgres
        authority. The step ends `spread_s` after the first, an interval after the last, so
        they are in flight when the next step runs, also after a late one."""
        self.bursts += 1
        burst = [(org, n) for n in range(calls) for org in self.wl.orgs[:3]]
        for org, n in burst:
            keys = [f"burst-{self.bursts}-{n}-{i}" for i in range(entries)]
            call = self.wl.bulk_set(org, schedule.NAMESPACES[n % 4], keys, server=server)
            self.background.append(asyncio.create_task(call))
            await asyncio.sleep(spread_s / len(burst))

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
        await self.kill_server(holder)

    async def kill_eraser(self) -> None:
        """SIGKILL the server that runs the erasures. A lease that moved since they were sent
        leaves the holder's kill untested, which the report says (`unproven`)."""
        holder = await self.blocking(self.d.holder)
        if holder != self.killed_target:
            self.report["unproven"].append(
                f"F4.kill: {self.killed_target} ran the erasures, "
                f"{holder or 'no server'} held the workers lease"
            )
        await self.kill_server(self.killed_target)

    async def kill_server(self, name: str) -> None:
        """SIGKILL `name`'s process group, which ends the sagas it runs: a contended scope's
        writers stop now."""
        self.killed = name
        self.stop_contended()
        await self.blocking(self.d.kill_server, name)
        self.fact("killed", name)
        await self.report_contended()

    def stop_contended(self) -> None:
        """The writers of each contended scope stop now, if its saga's end has not stopped
        them."""
        for e in self.wl.ledger.erasures:
            if e.contended:
                e.t_stop = e.t_stop or time.time()

    async def report_contended(self) -> None:
        """The status the kill left each contended scope's saga in (empty when it had none,
        `unknown` when no server listed it), and the writes that saga met. Read once the
        kill is done, so it waits for no answer: the saga's row outlives its process, and
        another server takes the saga up only once its lease has expired."""
        states: dict[str, str] = {}
        for e in [e for e in self.wl.ledger.erasures if e.contended]:
            for _ in range(20):  # the list goes to any server, the killed one too
                if (state := await self.wl.saga_status(e)) is not None:
                    break
                await asyncio.sleep(0.2)
            states[e.scope_type] = "unknown" if state is None else state
            self.fact(f"contended_{e.scope_type}_writes", self.wl.met(e))
        if states:
            self.fact("contended_sagas_at_kill", states)

    async def restart_killed(self) -> None:
        await self.blocking(self.d.restart_server, self.killed)

    # -- F6: lease takeover -----------------------------------------------------------------

    def _holder_proxy(self) -> Any:
        s = self.d.servers[self.holder]
        proxy = s.pg if self.lease_store == "pg" else s.ch
        assert proxy is not None
        return proxy

    async def delay_holder(self, store: str, delay_s: float) -> None:
        """The holder's proxy to the store holding its lease holds every request: Postgres
        under the Postgres authority, ClickHouse (the KeeperMap key) under
        ClickHouse-only."""
        self.holder = await self.blocking(self.d.holder)
        if not self.holder:
            raise GateError("F6: no server holds the workers lease")
        self.term = await self.blocking(self.d.lease_term)
        self.lease_store = store
        proxy = self._holder_proxy()
        proxy.released.clear()
        self.delayed = proxy.delayed
        self.d.proxies.set(proxy, "delay", match=b"", delay_s=delay_s)

    async def stop_holder(self) -> None:
        proc = self.d.servers[self.holder].proc
        assert proc is not None
        proc.signal(signal.SIGSTOP)

    async def wait_new_term(self) -> None:
        end = time.monotonic() + 4 * self.lease_ttl_s
        while await self.blocking(self.d.lease_term) in (self.term, ""):
            if time.monotonic() > end:
                raise GateError(f"{self.phase}: no new workers-lease term")
            await asyncio.sleep(1)
        self.fact("new_holder", await self.blocking(self.d.holder))

    async def pass_holder(self) -> None:
        self.d.proxies.set(self._holder_proxy(), "pass", match=b"")

    async def cont_holder(self) -> None:
        proc = self.d.servers[self.holder].proc
        assert proc is not None
        proc.signal(signal.SIGCONT)
        # Each held statement goes upstream its hold after its arrival, and lands: under
        # ClickHouse-only no token fences it, and the oracle judges what it changed.
        await asyncio.sleep(2 * schedule.LEASE_TTL_S + 5)
        self.fact("held", self._holder_proxy().delayed - self.delayed)

    async def check_stale_term_writes(self) -> None:
        proxy = self._holder_proxy()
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
        await self.blocking(self._replicated().kill_replica, replica)

    async def switch_b_to_ch1(self) -> None:
        b = self.d.servers["B"]
        assert b.ch is not None
        self.d.proxies.switch(b.ch, "127.0.0.1", CH_PORTS[0])

    async def start_replica(self, replica: int) -> None:
        await self.blocking(self._replicated().start_replica, replica)

    async def switch_b_back(self) -> None:
        b = self.d.servers["B"]
        assert b.ch is not None
        self.d.proxies.switch(b.ch, "127.0.0.1", CH_PORTS[1])
        self.fact("markers_at_heal", await self.blocking(self._pg().markers, schedule.ORGS))

    async def kill_both_replicas(self) -> None:
        for replica in (1, 2):
            await self.kill_replica(replica)

    async def start_both_replicas(self) -> None:
        for replica in (1, 2):
            await self.blocking(self._replicated().start_replica, replica)
        await self.blocking(
            lambda: wait_for(lambda: all(answers(p) for p in CH_PORTS), 300, "both replicas")
        )

    async def wait_caught_up(self, fault: str) -> None:
        """Both replicas serve and hold every entry, merges apart, that their tables' logs had
        when the wait began; the run fails when one has not within CATCH_UP_S. The wait is
        reported under `fault`, the fault this step heals."""
        d = self._replicated()
        start = time.monotonic()
        for replica in (1, 2):
            await self.blocking(d.catch_up, replica, CATCH_UP_S)
        self.fact(f"{fault}_caught_up_s", round(time.monotonic() - start, 1))

    # -- the leakage file -------------------------------------------------------------------

    async def restart_for_leakage(self) -> None:
        """The servers restarted with no workers, as the tenant-isolation job runs its own,
        so the mirror sender holds the security mirrors' senders, and with the settings the
        file's cases need (schedule.LEAKAGE_ENV)."""
        self.workers_before = {n: s.workers for n, s in self.d.servers.items()}
        self.d.plan_env.update(schedule.LEAKAGE_ENV)
        self.sender = self.d.start_mirror_sender()
        await self._restart_all(dict.fromkeys(self.d.servers, "off"))

    async def restart_after_leakage(self) -> None:
        """The servers as they were, for the steps after: each with the workers it had, and the
        stub, which alone embeds a sentinel as the stored rows' vectors have it."""
        for name in schedule.LEAKAGE_ENV:
            del self.d.plan_env[name]
        await self._restart_all(self.workers_before)
        if self.sender is not None:
            await self.blocking(self.sender.stop)
            self.sender = None

    async def _restart_all(self, workers: Mapping[str, str]) -> None:
        """Every server stopped, the changed embedder published, and each started again. A
        server whose embedder is not the published one answers 503 CONFIG_DRIFT."""
        for name in workers:
            await self.blocking(self.d.stop_server, name)
        await self.blocking(self.d.loom, "deployment", "publish", "--yes")
        for name, mode in workers.items():
            await self.blocking(lambda n=name, m=mode: self.d.start_server(n, workers=m))

    async def leakage(self) -> None:
        """tests/integration/test_cross_principal_leakage.py against server A, where
        a skip fails the run as a failure does. Under the Postgres authority it leaves out
        the cases that only ClickHouse's can run (schedule.LEAKAGE_CLICKHOUSE_ALONE)."""
        env = self._replicated().leakage_env()
        path = "tests/integration/test_cross_principal_leakage.py"
        on_postgres = isinstance(self.d, PostgresDeployment)
        left_out = schedule.LEAKAGE_CLICKHOUSE_ALONE if on_postgres else ()
        argv = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "tests._no_skips",
            # The order of the cases, which this seed makes the same again.
            "-p",
            "randomly",
            f"--randomly-seed={self.seed}",
            *(f"--deselect={path}::{case}" for case in left_out),
            path,
        ]
        limit = schedule.LEAKAGE_KILL_MIN[self.d.profile]
        proc = Proc("leakage", argv, env, self.d.logs)

        def run() -> int | None:
            """The file's exit code; None when it was killed at the limit, with the servers
            its cases started."""
            self.d.extras.append(proc)
            proc.start()
            assert proc.popen is not None
            try:
                return proc.popen.wait(timeout=60 * limit)
            except subprocess.TimeoutExpired:
                return None
            finally:
                proc.stop()

        code = await self.blocking(run)
        self.fact("exit", code)
        if code != 0:
            ended = f"killed after {limit:g} minutes" if code is None else f"exited {code}"
            self.violations.append(
                oracle.Violation(
                    "I3", "test_cross_principal_leakage.py", f"{ended}; see logs/leakage.log"
                )
            )

    # -- content cases ----------------------------------------------------------------------

    async def child_case(self, command: str, case: str) -> None:
        """A content case run in a child on the run's shards (child.py `command`); each
        problem it finds is a violation of the invariant it judges."""
        d = self.d
        assert isinstance(d, ContentDeployment), d.profile
        found = await self.blocking(
            lambda: d.child(command, {"case": case, "shards": d.shard_targets()})
        )
        self.fact(case, found["problems"])
        for problem in found["problems"]:
            self.violations.append(oracle.Violation(found["invariant"], case, problem))

    # -- F4: concurrent erasure, last -------------------------------------------------------

    async def registry_required(self) -> None:
        pg = self._pg()
        await self.blocking(lambda: pg.loom("settings", "set", "org_registry_required", "true"))
        sql = (
            "SELECT count(*) FROM loom.org_registry_state"
            " WHERE required_at IS NOT NULL AND backfilled_at IS NOT NULL"
        )
        await self.blocking(
            lambda: wait_for(
                lambda: pg.psql(pg.primary, sql) not in ("", "0"),
                600,
                "the required registry",
            )
        )

    async def wait_holder(self) -> None:
        await self.blocking(
            lambda: wait_for(lambda: bool(self.d.holder()), 300, "a workers-lease holder")
        )

    async def suspend_and_delete_d(self, immediate: bool) -> None:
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
            raise GateError(f"F4: org.update suspended answered {a}")
        self.wl.stopped_orgs.add(org)
        body: dict[str, Any] = {"name": org}
        if immediate:
            body |= {"immediate": True, "reason": "fault gate"}
        a = await self.wl.client.call(url, "org.delete", body, org=schedule.ADMIN_ORG, admin=True)
        if a.status != 200:
            raise GateError(f"F4: org.delete answered {a}")
        self.deleted.add(org)

    async def erase_f4(self) -> None:
        """The erasures, sent to the workers-lease holder, which the kill ends. Under the
        Postgres authority a web process runs its sagas one at a time, so there the second
        contended erasure goes to another server."""
        holder = await self.blocking(self.d.holder)
        second = holder
        if isinstance(self.d, PostgresDeployment):
            second = next(name for name in self.wl.urls if name != holder)
        await self._send_f4(holder, second)
        self.killed_target = holder

    async def _send_f4(self, first: str, second: str) -> None:
        """The contended erasures, one to each server and each beside writes of its own, then
        the quiet ones to `first` once both contended sagas are registered: the kill stops
        those scopes' writers, so a saga that starts after it would run on a quiet scope."""
        servers = itertools.cycle((first, second))
        for scope_type, org, value, contended in schedule.F4_SCOPES:
            if contended:
                here = self.wl.org(org)
                self._erase(scope_type, here, value, contended=True, server=next(servers))
                contend = self._contend(scope_type, here, value)
                self.background.append(asyncio.create_task(contend))
        await self._registered_sagas()
        for scope_type, org, value, contended in schedule.F4_SCOPES:
            if not contended:
                self._erase(scope_type, self.wl.org(org), value, server=first)

    async def _contend(self, scope_type: str, org: str, value: str) -> None:
        """Bulk writes in a contended scope until its writers stop, four at most once its saga
        is registered: the writers' own rate leaves about none there before the kill. One
        after another, and the two scopes' in different namespaces at first, since calls to
        one namespace wait for each other under the Postgres authority."""
        met = 0
        for n in itertools.count():
            user, namespace = (
                (value, schedule.NAMESPACES[(n + 1) % 4])
                if scope_type == "user_id"
                else ("-", value)
            )
            if self.wl.blocked(schedule.Op("memory.bulk_set", org, namespace, user, "-", "")):
                break  # its writers stopped at the kill
            keys = [f"contend-{scope_type}-{n}-{i}" for i in range(10)]
            await self.wl.bulk_set(org, namespace, keys, user, server="A")
            erasures = [
                e for e in self.wl.ledger.erasures if e.contended and e.scope_type == scope_type
            ]
            met += any(e.accepted is not None for e in erasures)
            if met == 4 or any(e.state != "in_progress" for e in erasures):
                break
            await asyncio.sleep(0.5)  # a refusal answers at once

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
        pass through its tables since B and C restarted; or, each an I2 violation, org D's
        deletion ended short of `done`, or past the wait only failed erasures are open."""
        org = schedule.ORGS[3]
        d = self._replicated()
        end = time.monotonic() + 3000
        while True:
            late = time.monotonic() > end
            pending = [e for e in self.wl.ledger.erasures if e.open()]
            step = await self.blocking(d.org_deletion_step, org)
            owed = await self.blocking(d.retirements_owed)
            [(passes,)] = await self.blocking(
                d.ch_query,
                1,
                "SELECT count() FROM loom.worker_status WHERE worker = 'erasure_reclaim'"
                " AND status IN ('ok', 'idle')"
                f" AND pass_finished > toDateTime({int(self.reclaim_from)})",
            )
            # Past the wait, the oracle reports each failed erasure as an I2 violation.
            erased = not pending or (late and all(e.state == "failed" for e in pending))
            if erased and step == org_deletions.DONE and owed == 0 and passes:
                break
            if step in (org_deletions.STUCK, org_deletions.CANCELLED):
                # A defect the gate found, not a harness failure: the run goes on to its
                # quiesce and oracle. Nothing re-activates org D, so `cancelled` is one too.
                self.violations.append(oracle.Violation("I2", "org D deletion", f"ended {step}"))
                break
            if late:
                raise GateError(
                    f"F4 not done: {len(pending)} erasures open, org D at {step}, "
                    f"{owed} retirements owed, {passes} compaction passes"
                )
            await asyncio.sleep(15)
        record = await self.blocking(d.deletion_record, org)
        stale = schedule.gate_env(d.profile)["LOOM_JWT_REVOCATION_MAX_STALE_SECONDS"]
        self.fact("deletion", {"S": stale, "D_and_stop_from": record})

    # -- quiesce and the oracle -------------------------------------------------------------

    async def quiesce(self) -> None:
        await self.wl.stop()
        # Past this, a delivery is waited for only until it is published (`owed_sql`). A
        # server may still commit a request its client gave up on, up to
        # server.core.write_deadline.DEADLINE_S after it admitted it.
        stopped = time.time() + TIMEOUT_S
        bound = await self.quiesce_bound()
        start = time.monotonic()
        while True:
            owed = await self.blocking(self.d.owed, self.wl.orgs, stopped)
            open_sagas = [t for t in self.background if not t.done()]
            if owed == 0 and not open_sagas:
                break
            if time.monotonic() - start > bound:
                self.violations.append(
                    oracle.Violation(
                        "quiesce",
                        self.phase,
                        f"{owed} still owed and {len(open_sagas)} erasures open"
                        f" after {bound:.0f} s",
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

    async def quiesce_bound(self) -> float:
        """How long a quiesce may take once the writers stopped."""
        return QUIESCE_S

    async def oracle(self) -> None:
        wl = self.wl
        report, markers = oracle.Report(), 0
        try:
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
                "erasures": [e.scope() for e in wl.ledger.erasures if e.state != "refused"],
                "ch_ports": list(self.d.ch_ports),
                "rewritten": oracle.rewritten(wl.ledger.writes, readback),
            }
            snap = child.load(await self.blocking(self.d.child, "snapshot", payload))
            for e in wl.ledger.erasures:
                if e.contended or e.scope_type == "speaker":
                    snap.residue[f"census of erasure {e.id}"] = {
                        t: n for t, n in e.census.items() if n
                    }
            report = oracle.judge(
                wl.ledger.writes,
                wl.ledger.reads,
                wl.ledger.erasures,
                readback,
                docs,
                snap,
                self.deleted,
                two_stores=self.d.two_stores,
            )
            markers = snap.markers
            statements, reads = await self.blocking(self.d.search_reads)
            cold_reads.judge(statements, reads, self.windows, report)
            await self.blocking(self.d.judge_backups, report)
            marks = [t for _, _, t in self.marks]
            for line in await wl.visibility(marks, self.deleted):
                report.add("I1", "search", line)
        finally:  # an error ends the run, whose report keeps the violations found before it
            report.violations = self.violations + report.violations
            self.violations = []
            self.report["oracles"].append(
                {
                    "phase": self.phase,
                    "violations": [str(v) for v in report.violations],
                    "derived": report.derived,
                    "notes": report.notes,
                    "markers": markers,
                }
            )


def _web_worker(pid: int) -> bool:
    try:
        return b"spawn_main" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def stop_times(
    marks: list[tuple[str, str, float]],
    writes: list[oracle.Write],
    erasures: Sequence[oracle.Erasure],
    judged: Sequence[float],
) -> dict[str, Any]:
    """Per fault: the stop time (the first write refused while it held to the first one
    acknowledged after its heal, before the next fault opened), the 5xx answers by code
    while it held, the writes open at some moment of it by outcome, the reads of a key that owed
    an acknowledged version (`judged`, when each was sent), and the scopes of the erasures
    first sent for it (since the heal before it) that a server took only after its heal, or
    never."""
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
        met = [w for w in writes if w.sent <= healed and w.answered >= start]
        before = max((t for _, k, t in marks if k == "heal" and t < healed), default=0.0)
        asked = [e for e in erasures if e.asked and before < e.asked <= healed]
        out[fault] = {
            "stop_s": round(stop, 1),
            "5xx": codes,
            "acknowledged": sum(w.acknowledged() for w in met),
            "unknown_outcome": sum(w.lost and not w.acknowledged() for w in met),
            "refused": sum(not (w.acknowledged() or w.lost) for w in met),
            "key_reads_judged": sum(start <= at <= healed for at in judged),
            "erasures_taken_after_heal": [
                e.scope_type for e in asked if e.accepted and e.accepted > healed
            ],
            "erasures_never_taken": [e.scope_type for e in asked if not e.accepted],
        }
    return out


def unproven(
    marks: Sequence[tuple[str, str, float]],
    restored: Mapping[str, float],
    writes: Sequence[oracle.Write],
    judged: Sequence[float],
) -> list[str]:
    """What a run without a violation still did not test: a fault with no write that was sent
    before its outage ended (`restored`, or its heal) and was then acknowledged or lost, and a
    run that judged no read of a key for its version (`judged`). F2.drop is left out:
    `wait_dropped` reports one no insert met, and it heals at that insert, so few writes fall
    in it. Reads are counted over the run, since a fault can refuse every read."""
    opened = {f: t for f, kind, t in marks if kind == "open"}
    out = []
    for fault, kind, healed in marks:
        if kind != "heal" or fault not in opened or fault == "F2.drop":
            continue
        start, end = opened[fault], restored.get(fault, healed)
        if not any(_met(w, start, end) for w in writes):
            out.append(f"{fault}: no write sent before its outage ended was acknowledged or lost")
    return out if judged else [*out, "no read of a key owed an acknowledged version"]


def _met(w: oracle.Write, start: float, end: float) -> bool:
    """Whether `w` met a fault that held from `start` to `end`: it was sent before the end and a
    server acknowledged it, then or later, or its outcome was lost; or it was open as the fault
    began and failed. One sent later and refused shows nothing, nor does one refused for
    capacity, which a server answers without the fault. The server that took it need not be one
    the fault stopped."""
    if w.sent > end or w.answered < start:
        return False
    if w.acknowledged() or w.lost:
        return True
    return w.sent <= start and w.status >= 500 and error_class(w.code, w.status)[0] != "capacity"


def write_artifact(path: Path, runner: Runner) -> None:
    """The report, with each fault's stop times and each erasure request a server answered with
    an error of its own: the gate sends one again, since its saga may exist, so nothing else
    would show it."""
    ledger = runner.wl.ledger
    failed = [a for a in ledger.other if a.get("failed")]
    report = {
        **runner.report,
        "stop_times": stop_times(runner.marks, ledger.writes, ledger.erasures, runner.wl.judged),
        "erasure_requests_failed": failed,
    }
    path.write_text(json.dumps(report, indent=2, default=str))
