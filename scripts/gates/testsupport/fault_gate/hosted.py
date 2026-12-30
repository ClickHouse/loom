"""The fault gate at a hosted rung (`--target hosted --rung <name>`): the fault timeline of
schedule.hosted() against a Postgres-authority cell on hosted services, at the load of the
rung's row (rungs.py).

The gate runs as a Job in the cell's namespace (.github/workflows/fault-gate-hosted.yml),
as the service account the chart's `faultProxy` block grants (docs/operations/kubernetes.md,
"Fault proxy"). Behind its Service it serves two things the cell's pods call: the control
endpoint the fault proxy sidecars poll (control.py), and the stub embedder, in processes of
its own, which the cell's embedding base URL names, so F7 can take it down. It reaches the
cell's web Service, the stores (for the oracle), the provider's failover call and the
Kubernetes API, and refuses to start without any of them (REQUIRED). Setup reads the cell's
workers-lease term, which the F1b, F5 and F6 timings follow, and its documents, and checks that
F1 can see a standby rebuilt and that F4 has its two web pods.

F1 goes through the provider's failover call and waits until another primary answers; F1b's
procedure stops and starts the cell's workloads and runs the reconcile as a Job built from
the workers pod template. F5 and F4's kill delete a pod. The other faults set the sidecars:
a sidecar that delays every Postgres request of one pod stands in for SIGSTOP (F3, F6),
since the Postgres sidecar relays TLS it cannot read. While a fault holds, and from
F4's choice of its pods to that fault's heal, the web HPA's floor is raised to its current
count.

`create_orgs` is the local gate's setup too (scripts/gates/fault_gate.py).
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import asyncpg
import httpx

from scripts.gates.testsupport.fault_gate import child, oracle, rungs, schedule
from scripts.gates.testsupport.fault_gate.control import Control
from scripts.gates.testsupport.fault_gate.deployment import (
    _OWED,
    ROOT,
    Deployment,
    GateError,
    _quietly,
)
from scripts.gates.testsupport.fault_gate.embedder import StubEmbedder
from scripts.gates.testsupport.fault_gate.faults import DELIVERIES_HELD, GUARDED, Runner
from scripts.gates.testsupport.fault_gate.workload import Answer, Workload
from server.core.election_fence import ELECTION

# What the gate's Job needs, each refused by name when unset.
REQUIRED = {
    "LOOM_FG_LOOM_URL": "the cell's web Service, as the gate's Job reaches it",
    "LOOM_FG_RELEASE": "the cell's Helm release, whose pods the gate acts on",
    "LOOM_FG_SIDECAR_TOKEN": "the fault proxy sidecars' token",
    "LOOM_FG_PG_FAILOVER_URL": "the provider's failover call",
    "LOOM_FG_PG_FAILOVER_TOKEN": "the failover call's credential",
    "POD_NAMESPACE": "the cell's namespace, where the gate's Job runs",
    "LOOM_JWT_SECRET": "the cell's signing root, which the gate mints its tokens under",
    "LOOM_SEALING_SECRET": "the cell's sealing root, which opens the sealed rows it scans",
    "LOOM_PG_DSN": "the cell's Postgres, which the oracle reads",
    "LOOM_CH_HOST": "the cell's ClickHouse service, which the oracle reads",
    "LOOM_CH_PORT": "its port",
    "LOOM_CH_USER": "its user",
    "LOOM_CH_PASSWORD": "its password",
}
CONTROL_PORT = 8790
EMBEDDER_PORT = 8791
# The stub embedder's processes: the cell's every embedding, about a thousand a second.
EMBEDDER_PROCESSES = 3
# How long the cell's pods may take to start polling the gate, and to be ready again.
POLL_WAIT_S = 120.0
READY_S = 900.0
# The provider's failover call may answer before the switch: how long another primary may
# take to answer after it, asked every PRIMARY_POLL_S.
FAILOVER_S = 600.0
PRIMARY_POLL_S = 2.0
# The provider rebuilds the standby after a failover.
STANDBY_S = 1800.0
# The sidecars' state is polled each second; a window waits this long for every pod.
ACK_S = 30.0
# How long a request a delay held at its release takes to go upstream.
UPSTREAM_S = 5.0
# How long a fault's backlog may take to drain before the report says it did not.
DRAIN_S = 1800.0
# What a read of the cell's Postgres can fail with while a failover moves it.
_PG_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
_SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_WORKLOADS = ("web", "workers")


def missing(environ: Mapping[str, str]) -> list[str]:
    """What the hosted gate needs and `environ` lacks, each with what it is."""
    return [f"{name} ({what})" for name, what in REQUIRED.items() if not environ.get(name)]


class Kube:
    """The cell's namespace through the Kubernetes API, as the gate's service account."""

    def __init__(self, namespace: str) -> None:
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.ns = namespace
        self.http = httpx.Client(
            base_url=f"https://{host}:{port}", verify=str(_SA / "ca.crt"), timeout=30.0
        )

    def call(self, method: str, path: str, body: Any = None, **params: Any) -> Any:
        # The projected token rotates: read it for each call.
        headers = {"Authorization": f"Bearer {(_SA / 'token').read_text().strip()}"}
        if method == "PATCH":
            headers["Content-Type"] = "application/merge-patch+json"
        r = self.http.request(
            method,
            path.format(ns=self.ns),
            headers=headers,
            params=params,
            content=None if body is None else json.dumps(body),
        )
        if r.status_code == 404 and method == "DELETE":
            return {}
        if not r.is_success:
            raise GateError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        return (
            r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
        )

    def items(self, path: str, selector: str) -> list[dict[str, Any]]:
        return list(self.call("GET", path, labelSelector=selector)["items"])


_DEPLOYMENTS = "/apis/apps/v1/namespaces/{ns}/deployments"
_STATEFULSETS = "/apis/apps/v1/namespaces/{ns}/statefulsets"
_PODS = "/api/v1/namespaces/{ns}/pods"
_HPAS = "/apis/autoscaling/v2/namespaces/{ns}/horizontalpodautoscalers"
_CRONJOBS = "/apis/batch/v1/namespaces/{ns}/cronjobs"
_JOBS = "/apis/batch/v1/namespaces/{ns}/jobs"


class HostedDeployment(Deployment):
    """A hosted cell, reached from the gate's Job. Its "server" A is the web Service. `kube`
    stands in for the Kubernetes API in a test."""

    profile = "postgres"
    two_stores = True
    samples_host = False

    def __init__(
        self, run_id: str, out: Path, env: Mapping[str, str], kube: Kube | None = None
    ) -> None:
        # Before the base's: its stub embedder reads it.
        self.env = dict(env)
        super().__init__(run_id, out)
        self.url = self.env["LOOM_FG_LOOM_URL"].rstrip("/")
        self.release = self.env["LOOM_FG_RELEASE"]
        self.kube = kube or Kube(self.env["POD_NAMESPACE"])
        self.control = Control(
            self.env["LOOM_FG_SIDECAR_TOKEN"],
            # Every address: the gate's Service fronts it, and each poll carries the token.
            host="0.0.0.0",
            port=int(self.env.get("LOOM_FG_CONTROL_PORT") or CONTROL_PORT),
        )
        # What the run changed in the cell, put back at teardown if a step failed first.
        self.scaled: dict[str, int] = {}
        self.suspended: dict[str, bool] = {}
        self.pinned: dict[str, int] = {}
        # Read at setup: the cell's workers-lease term and the documents it holds.
        self.lease_ttl_s = 0
        self.documents = 0

    def stub_embedder(self) -> StubEmbedder:
        port = int(self.env.get("LOOM_FG_EMBEDDER_PORT") or EMBEDDER_PORT)
        # Every address: the cell's pods call it through the gate's Service.
        return StubEmbedder(host="0.0.0.0", port=port, processes=EMBEDDER_PROCESSES)

    @property
    def ch_ports(self) -> tuple[int, ...]:
        return (int(self.env["LOOM_CH_PORT"]),)

    def cli_env(self, **extra: str) -> dict[str, str]:
        path = os.pathsep.join([str(ROOT), str(ROOT / "sdk" / "python")])
        return {**os.environ, "PYTHONPATH": path, **extra}

    # -- the cell's pods --------------------------------------------------------------------

    def selector(self, component: str) -> str:
        return f"app.kubernetes.io/instance={self.release},app.kubernetes.io/component={component}"

    def pods(self, component: str | None = None) -> list[dict[str, Any]]:
        """The cell's running web and workers pods (one component's with `component`)."""
        out = []
        for c in (component,) if component else _WORKLOADS:
            for pod in self.kube.items(_PODS, self.selector(c)):
                if pod["status"].get("phase") == "Running" and not pod["metadata"].get(
                    "deletionTimestamp"
                ):
                    out.append(pod)
        return sorted(out, key=lambda p: p["metadata"]["name"])

    def pod_names(self, component: str | None = None) -> list[str]:
        return [p["metadata"]["name"] for p in self.pods(component)]

    def eraser_pods(self) -> tuple[str, str]:
        """The web pods F4 sends its erasures to: the one the kill deletes and another."""
        names = self.pod_names("web")
        if len(names) < 2:
            raise GateError(f"the cell runs {len(names)} web pods, and F4 needs two")
        return names[0], names[-1]

    def pod_url(self, name: str) -> str:
        (pod,) = [p for p in self.pods("web") if p["metadata"]["name"] == name]
        return f"http://{pod['status']['podIP']}:7777"

    def delete_pod(self, name: str) -> None:
        self.kube.call("DELETE", f"{_PODS}/{name}", gracePeriodSeconds=0)

    def _workloads(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (f"{_DEPLOYMENTS}/{d['metadata']['name']}", d)
            for d in self.kube.items(_DEPLOYMENTS, self.selector("web"))
        ] + [
            (f"{_STATEFULSETS}/{s['metadata']['name']}", s)
            for s in self.kube.items(_STATEFULSETS, self.selector("workers"))
        ]

    def wait_ready(self) -> float:
        """Seconds until every web and workers pod the workloads want is ready."""
        start = time.monotonic()
        while True:
            short = [
                path
                for path, w in self._workloads()
                if int(w["status"].get("readyReplicas") or 0) < int(w["spec"].get("replicas") or 0)
            ]
            if not short:
                return time.monotonic() - start
            if time.monotonic() - start > READY_S:
                raise GateError(f"not ready within {READY_S:.0f} s: {', '.join(short)}")
            time.sleep(5)

    def stop_loom(self) -> None:
        """F1b's stop: each workload's count recorded, every one scaled to 0 (an HPA leaves
        a target at 0 alone), the analytics export suspended, until no Loom pod runs."""
        for path, w in self._workloads():
            self.scaled.setdefault(path, int(w["spec"].get("replicas") or 0))
            self.kube.call("PATCH", f"{path}/scale", {"spec": {"replicas": 0}})
        for job in self.kube.items(_CRONJOBS, f"app.kubernetes.io/instance={self.release}"):
            path = f"{_CRONJOBS}/{job['metadata']['name']}"
            self.suspended.setdefault(path, bool(job["spec"].get("suspend")))
            self.kube.call("PATCH", path, {"spec": {"suspend": True}})
        end = time.monotonic() + READY_S
        while self.kube.items(
            _PODS,
            f"app.kubernetes.io/instance={self.release},"
            "app.kubernetes.io/component in (web,workers)",
        ):
            if time.monotonic() > end:
                raise GateError("Loom pods still run after the stop")
            time.sleep(2)

    def start_loom(self) -> None:
        for path, replicas in self.scaled.items():
            self.kube.call("PATCH", f"{path}/scale", {"spec": {"replicas": replicas}})
        for path, suspend in self.suspended.items():
            self.kube.call("PATCH", path, {"spec": {"suspend": suspend}})
        self.scaled, self.suspended = {}, {}

    def pin_hpa(self) -> None:
        """Each HPA's floor raised to its current count, so a window keeps its pods."""
        for hpa in self.kube.items(_HPAS, f"app.kubernetes.io/instance={self.release}"):
            path = f"{_HPAS}/{hpa['metadata']['name']}"
            current = int(hpa["status"].get("currentReplicas") or hpa["spec"]["minReplicas"])
            self.pinned.setdefault(path, int(hpa["spec"]["minReplicas"]))
            self.kube.call("PATCH", path, {"spec": {"minReplicas": max(1, current)}})

    def unpin_hpa(self) -> None:
        for path, floor in self.pinned.items():
            self.kube.call("PATCH", path, {"spec": {"minReplicas": floor}})
        self.pinned = {}

    def reconcile(self, point: str) -> str:
        """`loom reconcile --restored postgres --point` and then `--apply`, as a Job built
        from the workers pod template, sidecars included; its log."""
        template = self._workloads()[-1][1]["spec"]["template"]
        spec = template["spec"]
        spec["restartPolicy"] = "Never"
        mounted = {v["name"] for v in spec.get("volumes", [])}
        for c in spec["containers"]:
            for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
                c.pop(probe, None)
            for m in c.get("volumeMounts", []):
                if m["name"] not in mounted:  # a claim template's volume: scratch here
                    spec.setdefault("volumes", []).append({"name": m["name"], "emptyDir": {}})
                    mounted.add(m["name"])
            if c["name"] == "loom":
                c["command"] = [
                    "sh",
                    "-c",
                    'loom reconcile --restored postgres --point "$1"'
                    ' && loom reconcile --restored postgres --point "$1" --apply',
                    "reconcile",
                    point,
                ]
                c.pop("args", None)
        name = f"loom-fault-{self.run_id}-reconcile"
        labels = {"app.kubernetes.io/instance": f"{self.release}-fault-gate"}
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "labels": labels},
            "spec": {
                "backoffLimit": 0,
                "template": {"metadata": {"labels": labels}, "spec": spec},
            },
        }
        self.kube.call("POST", _JOBS, job)
        try:
            end = time.monotonic() + 1800
            while True:
                status = self.kube.call("GET", f"{_JOBS}/{name}")["status"]
                if status.get("succeeded") or status.get("failed"):
                    break
                if time.monotonic() > end:
                    raise GateError("the reconcile Job ran past 30 min")
                time.sleep(5)
            pods = self.kube.items(_PODS, f"job-name={name}")
            log = (
                self.kube.call(
                    "GET", f"{_PODS}/{pods[0]['metadata']['name']}/log", container="loom"
                )
                if pods
                else ""
            )
            (self.logs / "reconcile.log").write_text(str(log))
            if status.get("failed"):
                raise GateError("the reconcile refused; see logs/reconcile.log")
            return str(log)
        finally:
            self.kube.call("DELETE", f"{_JOBS}/{name}", propagationPolicy="Background")

    # -- the cell's Postgres ----------------------------------------------------------------

    def pg(self, sql: str, *args: Any) -> Any:
        """One value of `sql` on the cell's Postgres."""

        async def one() -> Any:
            conn = await asyncpg.connect(self.env["LOOM_PG_DSN"])
            try:
                return await conn.fetchval(sql, *args)
            finally:
                await conn.close()

        return asyncio.run(one())

    def holder(self) -> str:
        """The pod holding the workers lease ("" for none): a holder is
        `<hostname>:<pid>:<nonce>`, and a pod's hostname is its name."""
        holder = self.pg(
            "SELECT holder FROM loom.leases WHERE name = $1"
            " AND renewed_at + make_interval(secs => ttl_s) > now()",
            ELECTION,
        )
        name = str(holder or "").split(":")[0]
        return name if name in self.pod_names() else ""

    def lease_term(self) -> str:
        return str(self.pg("SELECT token FROM loom.leases WHERE name = $1", ELECTION) or "")

    def primary(self) -> str:
        """The primary the cell's DSN reaches, by its address and start time; "" while the
        DSN reaches a standby or nothing answers."""
        try:
            return str(
                self.pg(
                    "SELECT CASE WHEN pg_is_in_recovery() THEN '' ELSE concat_ws(' ',"
                    " inet_server_addr()::text, pg_postmaster_start_time()::text) END"
                )
                or ""
            )
        except _PG_ERRORS:
            return ""

    def owed(self, orgs: tuple[str, ...]) -> int:
        counts = " + ".join(
            f"(SELECT count(*) FROM {t} WHERE org = ANY($1::text[]))" for t in _OWED
        )
        return int(self.pg(f"SELECT {counts}", list(orgs)) or 0)

    # -- setup and teardown -----------------------------------------------------------------

    def setup(self) -> dict[str, float]:
        """The cell's facts, read where the cell keeps them, and both stores answering; then
        the control endpoint and the stub embedder, until every Loom pod's sidecars poll."""
        start = time.monotonic()
        self.lease_ttl_s = int(
            self.pg("SELECT ttl_s FROM loom.leases WHERE name = $1", ELECTION) or 0
        )
        if not self.lease_ttl_s:
            raise GateError("the cell holds no workers lease: no workers pod has run")
        # F4 is the last fault, so a cell too small for it, now or once idle, stops here.
        self.eraser_pods()
        for hpa in self.kube.items(_HPAS, f"app.kubernetes.io/instance={self.release}"):
            if int(hpa["spec"]["minReplicas"]) < 2:
                raise GateError("the web HPA can leave one pod, and F4 needs two: raise its floor")
        # The planner's count, which a loaded table's last analyze keeps.
        self.documents = max(
            0,
            int(
                self.pg(
                    "SELECT reltuples::bigint FROM pg_class"
                    " WHERE oid = 'loom.knowledge_heads'::regclass"
                )
                or 0
            ),
        )
        if not self.env.get("LOOM_FG_PG_STANDBY_URL") and not self.pg(
            "SELECT pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')"
        ):
            raise GateError(
                "LOOM_FG_PG_STANDBY_URL is unset and the cell's Postgres role lacks"
                " pg_read_all_stats, without which pg_stat_replication hides sync_state:"
                " F1 could not see a standby rebuilt"
            )
        client = child._ch(self.ch_ports[0])
        try:
            client.query("SELECT 1")
        finally:
            client.close()
        stores = time.monotonic() - start
        self.control.start()
        self.embedder.start()
        waited = self.wait_polled()
        return {
            "stores": stores,
            "migrate": 0.0,
            "sidecars": waited,
            "setup": time.monotonic() - start,
        }

    def wait_polled(self) -> float:
        """Seconds until each Loom pod's sidecars poll the gate."""
        start = time.monotonic()
        while True:
            pods = self.pod_names()
            silent = [
                f"{p} ({group})"
                for group in ("ch", "pg")
                for p in self.control.missing(group, 0, pods)
            ]
            if pods and not silent:
                return time.monotonic() - start
            if time.monotonic() - start > POLL_WAIT_S:
                raise GateError(
                    "these pods' fault proxy sidecars do not poll the gate: "
                    + (", ".join(silent) or "no Loom pod runs")
                )
            time.sleep(2)

    def teardown(self) -> None:
        """Every sidecar back to pass, and what the run changed in the cell put back."""
        for group in ("ch", "pg"):
            _quietly(functools.partial(self.control.set, group, "pass"))
        _quietly(self.unpin_hpa)
        _quietly(self.start_loom)
        time.sleep(3)  # a poll or two, so the sidecars take the pass
        _quietly(self.control.stop)
        super().teardown()


class HostedRunner(Runner):
    """The hosted steps of schedule.hosted(); the workload, the erasures and F7 are the
    local runner's."""

    d: HostedDeployment

    def __init__(self, d: HostedDeployment, wl: Workload, seed: int, rung: rungs.Rung) -> None:
        super().__init__(d, wl, seed)
        self.rung = rung
        self.seeded_until = 0.0
        self.opened_at: dict[str, tuple[float, int]] = {}
        # The fault whose opening step has not yet set a sidecar mode.
        self.opening = ""
        # (phase, fault) -> what was owed at the heal, and the drain of that backlog, which
        # is settled at the quiesce.
        self.drains: dict[tuple[str, str], tuple[int | None, asyncio.Task[float | None]]] = {}
        self.eraser = ""
        self.switched = 0.0  # F1: when another primary answered
        self.delays = 0  # F2: the sidecars' delayed requests before the window
        self.sender_delay_s = 0.0  # F3: how long the sender's sidecar holds a request

    # -- phases and windows -----------------------------------------------------------------

    async def run_phase(self, phase: schedule.Phase) -> None:
        start = time.monotonic()
        await super().run_phase(phase)
        self.load(phase.name, time.monotonic() - start)

    def load(self, phase: str, seconds: float) -> None:
        """The requests a second the phase's loops sent of each op, with those the in-flight
        cap skipped and those that got no answer. The steady phase, the load each fault then
        meets, fails the run when it falls short of the row."""
        counts: dict[str, dict[str, int]] = {"sent": {}, "skipped": {}, "unanswered": {}}
        for (p, kind, op), n in self.wl.counts.items():
            if p == phase:
                counts[kind][op] = n
        if not counts["sent"]:
            return
        self.report.setdefault("load", {})[phase] = {
            "per_s": {op: round(n / seconds, 1) for op, n in sorted(counts["sent"].items())},
            "skipped": counts["skipped"],
            "unanswered": counts["unanswered"],
        }
        if phase == "steady":
            short = self.rung.short_of_load(counts["sent"], counts["unanswered"], seconds)
            if short:
                raise GateError(f"the steady phase fell short of rung {self.rung.name}: {short}")

    async def opened(self, fault: str) -> None:
        await self.blocking(self.d.pin_hpa)
        owed = await self.blocking(self.d.owed, self.wl.orgs)
        self.opened_at[fault] = (time.time(), owed)
        self.opening = fault

    async def healed(self, fault: str) -> None:
        self.opening = ""
        await self.blocking(self.d.unpin_hpa)
        start, before = self.opened_at.pop(fault, (time.time(), 0))
        self.fact(f"{fault}_waited_past_heal", self.wl.waiting(start))
        at_heal = await self._owed()
        self.drains[(self.phase, fault)] = (at_heal, asyncio.create_task(self._drain(before)))

    async def _owed(self) -> int | None:
        """What is owed, or None while a failover refuses the read."""
        try:
            return await self.blocking(self.d.owed, self.wl.orgs)
        except _PG_ERRORS:
            return None

    async def _drain(self, before: int) -> float | None:
        """How long the backlog takes to fall back to what was owed when the fault opened,
        or None past DRAIN_S. A read the failover refuses is tried again."""
        start = time.monotonic()
        while time.monotonic() - start < DRAIN_S:
            owed = await self._owed()
            if owed is not None and owed <= before:
                return round(time.monotonic() - start, 1)
            await asyncio.sleep(10)
        return None

    async def settle_drains(self) -> None:
        """Each fault's backlog at its heal and its drain into its phase's report. A drain
        still running when the writers stop ends there and says so; one that failed is
        named."""
        for (phase, fault), (at_heal, task) in self.drains.items():
            task.cancel()
            await asyncio.wait([task])
            figures: dict[str, Any] = {"at_heal": at_heal}
            if task.cancelled():
                figures["drain"] = "still draining when the writers stopped"
            elif task.exception() is not None:
                figures["drain"] = f"failed: {task.exception()!r}"
            elif task.result() is None:
                figures["drain"] = f"not drained in {DRAIN_S:.0f} s"
            else:
                figures["drain_s"] = task.result()
            self.report["faults"].setdefault(phase, {})[f"{fault}_backlog"] = figures
        self.drains = {}

    async def set_mode(
        self, group: str, mode: str = "pass", *, pod: str = "", **params: Any
    ) -> None:
        """A sidecar mode, once every running pod's sidecar of `group` acknowledged it; the
        window's open mark moves to that time."""
        generation = self.d.control.set(group, mode, pod=pod, **params)
        pods = [pod] if pod else await self.blocking(self.d.pod_names)
        end = time.monotonic() + ACK_S
        while missing := self.d.control.missing(group, generation, pods):
            if time.monotonic() > end:
                raise GateError(f"{group} sidecars of {', '.join(missing)} did not take {mode}")
            await asyncio.sleep(0.2)
        if self.opening and mode != "pass":
            # The window opened once the last running pod took the mode.
            at = max(
                i
                for i, (f, kind, _) in enumerate(self.marks)
                if (f, kind) == (self.opening, "open")
            )
            self.marks[at] = (self.opening, "open", time.time())
            self.opening = ""

    def _counts(self, group: str, key: str, pod: str = "") -> int:
        states = self.d.control.states(group)
        return sum(int(s.get(key) or 0) for p, s in states.items() if not pod or p == pod)

    # -- preload and the steady state ------------------------------------------------------

    async def preload(self, memories: int = 0, chunks: int = 20_000, turns: int = 800) -> None:
        await super().preload(int(memories or self.rung.seeded.value), chunks, turns)
        self.seeded_until = time.time()
        # Measured at setup; the gate refuses a cell well short of the row.
        self.report["preload"]["documents_held"] = self.d.documents

    async def wait_steady(self) -> None:
        """Setup holds until the owed deliveries stop growing at the offered rate."""
        start = time.monotonic()
        samples: list[int] = []
        while True:
            samples.append(await self.blocking(self.d.owed, self.wl.orgs))
            # Steady once the newest sample is no higher than the one two minutes before.
            if len(samples) > 4 and samples[-1] <= samples[-5]:
                break
            if time.monotonic() - start > rungs.STEADY_S:
                raise GateError(
                    f"the owed deliveries kept growing for {rungs.STEADY_S:.0f} s at the "
                    f"offered rate: {samples[-5:]}"
                )
            await asyncio.sleep(30)
        self.fact("steady_after_s", round(time.monotonic() - start, 1))
        self.fact("owed", samples[-1])

    # -- F1: the provider's failover --------------------------------------------------------

    async def failover(self) -> None:
        """The provider's failover call, then the wait until another primary answers, since
        the call may answer before the switch. Its answer goes in the report, where whether
        the failover kept every acknowledged write is judged by hand
        (docs/architecture/failure-and-recovery.md, "Hosted rungs")."""
        before = await self.blocking(self.d.primary)
        if not before:
            raise GateError(f"{self.phase}: no primary answered before the failover")
        self.t_kill = time.monotonic()
        env = self.d.env
        body = json.loads(env.get("LOOM_FG_PG_FAILOVER_BODY") or "{}")
        async with httpx.AsyncClient(timeout=120.0) as http:
            r = await http.post(
                env["LOOM_FG_PG_FAILOVER_URL"],
                json=body,
                headers={"Authorization": f"Bearer {env['LOOM_FG_PG_FAILOVER_TOKEN']}"},
            )
        self.fact("provider_answer", {"status": r.status_code, "body": r.text[:2000]})
        if not r.is_success:
            raise GateError(f"{self.phase}: the provider's failover call answered {r.status_code}")
        end = time.monotonic() + FAILOVER_S
        while (after := await self.blocking(self.d.primary)) in ("", before):
            if time.monotonic() > end:
                raise GateError(
                    f"{self.phase}: the primary ({before}) still answered {FAILOVER_S:.0f} s"
                    " after the failover call"
                )
            await asyncio.sleep(PRIMARY_POLL_S)
        self.switched = time.time()
        switched_s = round(time.monotonic() - self.t_kill, 1)
        self.fact("primary", {"before": before, "after": after, "switched_s": switched_s})

    async def wait_resumed(self) -> None:
        """A write sent after another primary answered is acknowledged."""
        end = time.monotonic() + 600
        while not self.wl.acknowledged_since(self.switched):
            if time.monotonic() > end:
                raise GateError(f"{self.phase}: no write acknowledged 10 min after the failover")
            await asyncio.sleep(1)
        self.fact("resumed_s", round(time.monotonic() - self.t_kill, 1))

    async def wait_sync_standby(self) -> None:
        """The provider rebuilt a synchronous standby: sync_state = 'sync', or the provider's
        status when it gives one (LOOM_FG_PG_STANDBY_URL answering `sync: true`)."""
        start = time.monotonic()
        url = self.d.env.get("LOOM_FG_PG_STANDBY_URL", "")
        while not await self._standby_in_sync(url):
            if time.monotonic() - start > STANDBY_S:
                raise GateError(f"{self.phase}: no synchronous standby in {STANDBY_S:.0f} s")
            await asyncio.sleep(5)
        self.fact("rebuild_s", round(time.monotonic() - start, 1))

    async def _standby_in_sync(self, url: str) -> bool:
        if url:
            async with httpx.AsyncClient(timeout=30.0) as http:
                headers = {"Authorization": f"Bearer {self.d.env['LOOM_FG_PG_FAILOVER_TOKEN']}"}
                try:
                    r = await http.get(url, headers=headers)
                    return r.is_success and bool(r.json().get("sync"))
                except (httpx.HTTPError, ValueError):
                    return False
        # Setup checked that the cell's role reads sync_state (pg_read_all_stats).
        sql = "SELECT count(*) FROM pg_stat_replication WHERE sync_state = 'sync'"
        try:
            return int(await self.blocking(self.d.pg, sql) or 0) > 0
        except _PG_ERRORS:
            return False

    async def stop_loom(self) -> None:
        start = time.monotonic()
        await self.blocking(self.d.stop_loom)
        self.fact("stop_s", round(time.monotonic() - start, 1))

    async def read_replay_point(self) -> None:
        sql = (
            "SELECT to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'UTC', "
            '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')'
        )
        self.point = str(await self.blocking(self.d.pg, sql) or "")
        if not self.point:
            raise GateError("F1b: the promoted node has no replay point")

    async def reconcile(self) -> None:
        start = time.monotonic()
        await self.blocking(self.d.reconcile, self.point)
        self.fact("reconcile_s", round(time.monotonic() - start, 1))

    async def start_loom(self) -> None:
        start = time.monotonic()
        await self.blocking(self.d.start_loom)
        await self.blocking(self.d.wait_ready)
        self.fact("start_s", round(time.monotonic() - start, 1))

    # -- F2: publication insert outage and late landing -------------------------------------

    async def ch_delay(self, match: str, delay_s: float) -> None:
        self.delays = self._counts("ch", "delayed")
        await self.set_mode("ch", "delay", match=match, delay_s=delay_s)

    async def ch_pass(self) -> None:
        await self.set_mode("ch", "pass")

    async def wait_holds_released(self, delay_s: float) -> None:
        """The window's own delayed requests, once each went upstream."""
        await asyncio.sleep(delay_s + 2)
        self.fact(f"held_{int(delay_s)}s", self._counts("ch", "delayed") - self.delays)

    async def drop_guarded_insert(self) -> None:
        self.drops = self._drops()
        await self.set_mode("ch", "drop_response", match=GUARDED.decode())

    def _drops(self) -> int:
        return self._counts("ch", "drops")

    async def check_late_sends(self) -> None:
        """No publication insert that started after its deadline wrote a row, on any of the
        service's replicas (clusterAllReplicas over the cluster Loom names)."""
        from server.settings import settings

        sql = (
            "SELECT count() FROM (SELECT toInt64OrZero(extract(query,"
            " 'toUnixTimestamp64Milli\\\\(now64\\\\(3\\\\)\\\\) > (\\\\d+)')) AS deadline_ms,"
            " toUnixTimestamp64Milli(query_start_time_microseconds) AS start_ms"
            " FROM clusterAllReplicas({cluster:String}, system.query_log)"
            " WHERE type = 'QueryFinish' AND written_rows > 0"
            " AND event_date >= yesterday() AND query LIKE '%rmt carry deadline%')"
            " WHERE deadline_ms > 0 AND start_ms > deadline_ms"
        )
        client = child._ch(self.d.ch_ports[0])
        try:
            rows = client.query(sql, parameters={"cluster": settings.ch_cluster}).result_rows
        finally:
            client.close()
        late = int(rows[0][0])
        self.fact("late_sends", late)
        if late:
            self.violations.append(
                oracle.Violation("F2", "service", f"{late} publication inserts landed late")
            )

    # -- F3: duplicate delivery -------------------------------------------------------------

    async def hold_publication_response(self) -> None:
        hold_s = 2 * schedule.LANE_TTL_S + 10
        await self.set_mode("ch", "hold", match=GUARDED.decode(), hold_s=hold_s)

    async def until_held(self) -> None:
        """A running pod's sidecar holds an insert's answer; a pod gone since keeps its last
        state at the control endpoint, so it is no sender."""
        end = time.monotonic() + schedule.HELD_S
        while True:
            live = set(await self.blocking(self.d.pod_names))
            states = self.d.control.states("ch")
            held = [p for p, s in sorted(states.items()) if s.get("held") and p in live]
            if held:
                break
            if time.monotonic() > end:
                raise GateError(f"F3: no publication insert was held in {schedule.HELD_S:.0f} s")
            await asyncio.sleep(0.5)
        self.stopped = held[0]

    async def delay_sender(self, delay_s: float) -> None:
        """The sender's Postgres sidecar holds every request past its claims' lease, while
        its ClickHouse sidecar holds the insert's answer: it stands in for SIGSTOP."""
        await self.set_mode("ch", "pass")
        await self.set_mode("pg", "delay", pod=self.stopped, delay_s=delay_s)
        self.sender_delay_s = delay_s
        self.stopped_at = time.monotonic()
        self.fact("sender", self.stopped)

    async def release_sender(self, stopped_s: float) -> None:
        """The sender's requests pass again `stopped_s` after the delay began, past its lane
        slot's TTL. A request held just before the pass still waits out the delay
        delay_sender set, so F3 heals once that went upstream too, as F6 does."""
        await asyncio.sleep(max(0.0, self.stopped_at + stopped_s - time.monotonic()))
        await self.set_mode("pg", "pass")
        await asyncio.sleep(self.sender_delay_s + UPSTREAM_S)

    # -- F5: process loss -------------------------------------------------------------------

    async def delete_web_pod(self, index: int) -> None:
        pods = await self.blocking(self.d.pod_names, "web")
        if not pods:
            raise GateError("F5: the cell runs no web pod")
        victim = pods[index % len(pods)]
        await self.blocking(self.d.delete_pod, victim)
        self.fact("deleted_web_pod", victim)

    async def wait_pods_ready(self) -> None:
        fault = self.marks[-1][0] if self.marks else self.phase
        self.fact(f"{fault}_ready_s", round(await self.blocking(self.d.wait_ready), 1))

    def _deliveries_held(self) -> int:
        return int(self.d.pg(DELIVERIES_HELD) or 0)

    async def delete_holder_pod(self) -> None:
        holder = await self.blocking(self.d.holder)
        if not holder:
            raise GateError(f"{self.phase}: no pod holds the workers lease")
        self.term = await self.blocking(self.d.lease_term)
        await self.blocking(self.d.delete_pod, holder)
        self.fact("deleted_holder", holder)

    # -- F6: lease takeover -----------------------------------------------------------------

    async def delay_holder(self, store: str, delay_s: float) -> None:
        """The holder pod's sidecar to the store holding its lease (Postgres, under the
        Postgres authority) holds every request."""
        self.holder = await self.blocking(self.d.holder)
        if not self.holder:
            raise GateError("F6: no pod holds the workers lease")
        self.term = await self.blocking(self.d.lease_term)
        self.lease_store = store
        self.delayed = self._counts(store, "delayed", self.holder)
        await self.set_mode(store, "delay", pod=self.holder, delay_s=delay_s)
        self.fact("holder", self.holder)

    async def pass_holder(self) -> None:
        await self.set_mode(self.lease_store, "pass")

    async def wait_released(self, delay_s: float) -> None:
        """The held requests went upstream under the stale term; the oracle judges what they
        changed, since the sidecar relays TLS it cannot read."""
        await asyncio.sleep(delay_s + UPSTREAM_S)
        held = self._counts(self.lease_store, "delayed", self.holder) - self.delayed
        self.fact("released", held)

    # -- F8: ClickHouse cut -----------------------------------------------------------------

    async def cut_clickhouse(self) -> None:
        await self.set_mode("ch", "cut", match="")

    # -- F4: concurrent erasure -------------------------------------------------------------

    async def erase_f4(self) -> None:
        """F4's erasures, all but the second contended one sent to one web pod by its
        address, so one deletion ends their sagas; the workers' erasure recovery resumes
        them. A web process runs its sagas one at a time, and two requests to one pod can
        meet the same process, so that second one goes to another pod. Only the
        erasures and their follow-up reads go to a named pod: the workload keeps the
        Service."""
        # Before the pods are chosen, so none is scaled away while it is named.
        await self.blocking(self.d.pin_hpa)
        self.eraser, second = await self.blocking(self.d.eraser_pods)
        self.wl.named["eraser"] = await self.blocking(self.d.pod_url, self.eraser)
        self.wl.named["eraser 2"] = await self.blocking(self.d.pod_url, second)
        await self._send_f4("eraser", "eraser 2")
        self.fact("eraser", self.eraser)

    async def cut_erasure_statement(self) -> None:
        before = self._counts("ch", "cuts", self.eraser)
        await self.set_mode("ch", "cut", pod=self.eraser, match="DELETE FROM")
        for _ in range(150):  # 15 s at most
            if self._counts("ch", "cuts", self.eraser) != before:
                break
            await asyncio.sleep(0.1)
        await self.set_mode("ch", "pass")
        self.fact("cut", self._counts("ch", "cuts", self.eraser) - before)

    async def delete_eraser_pod(self) -> None:
        self.stop_contended()
        await self.blocking(self.d.delete_pod, self.eraser)
        # The sagas' status is read through the Service from now on.
        self.wl.named["eraser"] = self.wl.named["eraser 2"] = self.d.url
        await self.report_contended()

    async def wait_f4_done(self) -> None:
        end = time.monotonic() + 3000
        while pending := [e for e in self.wl.ledger.erasures if e.state == "in_progress"]:
            if time.monotonic() > end:
                raise GateError(f"F4 not done: {len(pending)} erasures open")
            await asyncio.sleep(15)

    # -- quiesce and the oracle -------------------------------------------------------------

    async def quiesce(self) -> None:
        await self.settle_drains()
        await super().quiesce()

    async def quiesce_bound(self) -> float:
        """The rung's bound: 10 minutes plus twice the time the offered write rate takes to
        produce what is owed when the writers stop."""
        owed = await self.blocking(self.d.owed, self.wl.orgs)
        bound = self.rung.quiesce_bound_s(owed)
        self.fact("owed_at_stop", owed)
        self.fact("bound_s", round(bound, 1))
        return bound

    async def oracle(self) -> None:
        wl = self.wl
        marks = [t for _, _, t in self.marks]
        judged = oracle.rung_writes(wl.ledger.writes, self.seeded_until, marks)
        readback, docs = await wl.readback(set(), judged)
        covered = {
            w.sentinel
            for w in wl.ledger.writes
            for e in wl.ledger.erasures
            if w.sentinel and e.covers(w)
        }
        payload = {
            "orgs": list(wl.orgs),
            "rung": True,
            "watched": sorted(covered),
            "erasures": [
                {
                    "id": e.id,
                    "scope_type": e.scope_type,
                    "org": e.org,
                    "value": e.value,
                    "contended": e.contended,
                    "meetings": list(e.meetings),
                }
                for e in wl.ledger.erasures
                if e.state != "refused"
            ],
            "ch_ports": list(self.d.ch_ports),
            "keys": oracle.unfound(judged, readback),
        }
        snap = child.load(await self.blocking(self.d.child, "snapshot", payload))
        for e in wl.ledger.erasures:
            if e.contended or e.scope_type == "speaker":
                snap.residue[f"census of erasure {e.id}"] = {t: n for t, n in e.census.items() if n}
        report = oracle.judge_rung(
            wl.ledger.writes, judged, wl.ledger.reads, wl.ledger.erasures, readback, docs, snap
        )
        for line in await wl.visibility(marks, set()):
            report.add("I1", "search", line)
        report.violations = self.violations + report.violations
        self.violations = []
        self.report["oracles"].append(
            {
                "phase": self.phase,
                "violations": [str(v) for v in report.violations],
                "derived": report.derived,
                "keyed": snap.keyed,
                "judged_writes": len(judged),
                # The reads none of the read checks could fault, counted, not kept.
                "reads_not_kept": wl.ledger.reads_not_kept,
            }
        )


# The 503s to a new org that a wait does not clear.
_FINAL_503 = ("ORG_REGISTRY_UNAVAILABLE", "TENANCY_REFUSED")


async def _placed(send: Callable[[], Awaitable[Answer]]) -> Answer:
    """The answer to a request that places an org, sent up to 60 times while it is a 503,
    such as the router's at its placement rate, or a 429, the cell's own request limits. The
    codes of `_FINAL_503` are final."""
    for _ in range(60):
        a = await send()
        if a.status not in (429, 503) or a.code in _FINAL_503:
            break
        await asyncio.sleep(5)
    return a


async def create_orgs(wl: Workload, url: str, admin: str) -> None:
    """The run's admin org, placed by its first request, then its workload orgs, each
    recording the conversations of every namespace its writers write into. The admin org
    has no registry row, so a cell whose org registry is required refuses it and the run
    stops here."""
    # With the org's own token: a platform admin's request places no org, its own included
    # (server/auth/tenancy.py, `scoped_to`).
    first = functools.partial(wl.client.call, url, "namespace.list", {"org": admin}, org=admin)
    a = await _placed(first)
    if a.status != 200:
        raise GateError(f"the first request of {admin} answered {a}")
    for org in wl.orgs:
        create = functools.partial(
            wl.client.call, url, "org.create", {"name": org}, org=admin, admin=True
        )
        a = await _placed(create)
        if a.status != 200:
            raise GateError(f"org.create {org} answered {a}")
    for org in wl.orgs:
        for namespace in schedule.namespaces(wl.stands_for(org)):
            body = {"org": org, "namespace": namespace, "enabled": True}
            a = await wl.client.call(url, "conversation.set_logging", body, org=org)
            if a.status != 200:
                raise GateError(f"conversation.set_logging {org}/{namespace} answered {a}")
    print(f"fault gate: {admin} placed, {len(wl.orgs)} orgs created", file=sys.stderr)
