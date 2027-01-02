"""The hosted fault gate's wiring: it refuses to start without each endpoint and credential
it needs, the workflow is dispatch only with a rung of rungs.py, and the gate's Job, its
Service and the chart's faultProxy values the workflow sets name the same account, ports and
labels, and the gate imports without pytest, as its image holds none. And its steps against
a stand-in for the Kubernetes API and the sidecars' polls: a window opens at the last pod's
acknowledgement, the HPA floors and the workloads' counts are put back, the reconcile Job is
the workers pod template, F4 sends its erasures alone to named pods, F3's sender is a
running pod and F3 heals once its held requests went upstream, F1 waits for another
primary, F5 ends at a new lease term, each fault reports its backlog at the heal, and the
stub embedder's processes serve one port and one mode. Every step of the hosted timeline is
a method of the hosted runner that takes its args, and a bounded ledger keeps every read the
oracle's read checks fault."""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from scripts.gates.testsupport.fault_gate import hosted, oracle, rungs, schedule
from scripts.gates.testsupport.fault_gate.deployment import GateError
from scripts.gates.testsupport.fault_gate.embedder import DIM, StubEmbedder
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Hit, Read, Write
from scripts.gates.testsupport.fault_gate.workload import Answer, Workload
from server.core import paths
from tests._inner_run import run_inner
from tests.unit.clock_fake import ManualClock, idle_time

WORKFLOW = paths.REPO_ROOT / ".github/workflows/fault-gate-hosted.yml"
MANIFEST = paths.REPO_ROOT / "deploy/fault-proxy/gate-job.yaml"


def _workflow() -> dict[Any, Any]:
    return dict(yaml.safe_load(WORKFLOW.read_text()))


def _runs() -> str:
    (job,) = _workflow()["jobs"].values()
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_the_gate_names_each_endpoint_it_lacks() -> None:
    assert hosted.missing({}) == [f"{name} ({what})" for name, what in hosted.REQUIRED.items()]
    full = dict.fromkeys(hosted.REQUIRED, "x")
    assert hosted.missing(full) == []
    assert hosted.missing({**full, "LOOM_FG_PG_FAILOVER_TOKEN": ""}) == [
        f"LOOM_FG_PG_FAILOVER_TOKEN ({hosted.REQUIRED['LOOM_FG_PG_FAILOVER_TOKEN']})"
    ]


def test_the_workflow_is_dispatched_with_a_rung_in_a_protected_environment() -> None:
    workflow = _workflow()
    # YAML 1.1 reads the key `on` as true.
    triggers = workflow[True]
    assert set(triggers) == {"workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["rung"]["options"] == sorted(rungs.RUNGS)
    (job,) = workflow["jobs"].values()
    assert job["environment"] == "fault-gate-hosted"
    margin, setup = int(job["env"]["MARGIN_MIN"]), int(job["env"]["SETUP_MIN"])
    # The steps before the gate starts: two builds and pushes, a 30 min upgrade and a 15 min
    # wait for the pod, beside the pull.
    assert setup >= 30 + 15
    for row in rungs.RUNGS.values():
        if row.job_timeout_min is not None:
            assert row.job_timeout_min.value + margin + setup <= 345, row.name


def test_the_gate_job_service_and_sidecars_agree() -> None:
    runs = _runs()
    listed = re.search(r"envsubst '([^']+)'", runs)
    assert listed, "the workflow applies the manifest through envsubst with no variable list"
    names = set(re.findall(r"\$\{(\w+)\}", listed[1]))
    text = MANIFEST.read_text()
    # Every variable the manifest names is substituted; the shell's own stay as written.
    placeholders = set(re.findall(r"\$\{(\w+)\}", text))
    assert placeholders - {"LOOM_FG_SEED"} == names
    for name in names:
        value = "1" if name == "DEADLINE_S" else f"v-{name.lower().replace('_', '-')}"
        text = text.replace(f"${{{name}}}", value)
    service, job = yaml.safe_load_all(text)
    pod = job["spec"]["template"]
    assert service["spec"]["selector"].items() <= pod["metadata"]["labels"].items()
    # The release's NetworkPolicy and Services select app.kubernetes.io/name: loom.
    assert pod["metadata"]["labels"]["app.kubernetes.io/name"] != "loom"
    ports = {p["name"]: p["port"] for p in service["spec"]["ports"]}
    assert ports == {"control": hosted.CONTROL_PORT, "embedder": hosted.EMBEDDER_PORT}
    assert pod["spec"]["serviceAccountName"] == "v-job"
    assert 'faultProxy.gateServiceAccount="$JOB"' in runs
    assert f'faultProxy.controlUrl="http://$JOB.$NAMESPACE.svc:{hosted.CONTROL_PORT}"' in runs
    (gate,) = pod["spec"]["containers"]
    assert gate["envFrom"] == [{"secretRef": {"name": "v-job-env"}}]
    assert 'create secret generic "$JOB-env"' in runs
    env = {e["name"] for e in gate["env"]}
    assert {"LOOM_FG_RELEASE", "POD_NAMESPACE"} <= env & hosted.REQUIRED.keys()
    # The env file's DSN names the CA bundle where the chart's does.
    (ca,) = [v for v in pod["spec"]["volumes"] if v["name"] == "pg-ca"]
    assert ca["secret"]["secretName"] == "v-pg-ca-secret"
    assert {"name": "pg-ca", "mountPath": "/etc/loom/pg-ca", "readOnly": True} in gate[
        "volumeMounts"
    ]
    # Every org name is new on each attempt of a run.
    assert 'RUN_ID="$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in runs
    assert "--reset-then-reuse-values" in runs and "--reuse-values " not in runs


def test_the_gate_imports_without_pytest() -> None:
    """The gate image holds no pytest: every module the gate imports, at the top of a file
    or in a function, loads with it blocked, as the image build checks. Of `scripts/` the
    image copies the gate and its package alone, and of `bench/` one module
    (deploy/fault-proxy/Dockerfile)."""
    code = (
        "import sys\n"
        "sys.modules['pytest'] = None\n"
        "from scripts.gates.testsupport.fault_gate import image\n"
        "image.imports()\n"
        "copied = {'scripts', 'scripts.gates', 'scripts.gates.fault_gate',"
        " 'scripts.gates.testsupport', 'scripts.gates.testsupport.fault_gate',"
        " 'bench', 'bench.content_scale_cloud'}\n"
        "print(*sorted(m for m in sys.modules if m.split('.')[0] in ('scripts', 'bench')"
        " and m not in copied and not m.startswith('scripts.gates.testsupport.fault_gate.')))\n"
    )
    # The image's path (deploy/fault-proxy/Dockerfile): the tree, then the Python SDK.
    path = os.pathsep.join([str(paths.REPO_ROOT), str(paths.REPO_ROOT / "sdk" / "python")])
    done = run_inner(
        [sys.executable, "-c", code], cwd=paths.REPO_ROOT, env={**os.environ, "PYTHONPATH": path}
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == [], "modules the image does not hold"


def test_every_hosted_step_is_a_runner_method_taking_its_args() -> None:
    for phase in schedule.hosted(7, 30.0, 30):
        for step in phase.steps:
            method = getattr(hosted.HostedRunner, step.name)
            inspect.signature(method).bind(None, **step.args)
            if step.after:
                assert callable(getattr(hosted.HostedRunner, f"until_{step.after}")), step


# -- the steps, against a stand-in for the Kubernetes API ----------------------------------

_LABELS = {"app.kubernetes.io/instance": "loom"}


def _pod(name: str, component: str, ip: str) -> dict[str, Any]:
    labels = {**_LABELS, "app.kubernetes.io/component": component}
    return {
        "metadata": {"name": name, "labels": labels},
        "status": {"phase": "Running", "podIP": ip},
    }


def _matches(labels: dict[str, str], selector: str) -> bool:
    for term in re.split(r",(?![^()]*\))", selector):
        if " in (" in term:
            key, _, values = term.partition(" in (")
            if labels.get(key) not in values.rstrip(")").split(","):
                return False
        elif labels.get(term.split("=")[0]) != term.split("=")[1]:
            return False
    return True


class _Kube:
    """The cell's namespace: objects listed by resource and label, every call recorded, and
    an answer for a call where one is set."""

    def __init__(self, objects: dict[str, list[dict[str, Any]]]) -> None:
        self.objects = objects
        self.calls: list[tuple[str, str, Any]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def call(self, method: str, path: str, body: Any = None, **params: Any) -> Any:
        path = path.format(ns="cell")
        self.calls.append((method, path, copy.deepcopy(body)))
        return self.answers.get((method, path), {})

    def items(self, path: str, selector: str) -> list[dict[str, Any]]:
        resource = path.rsplit("/", 1)[-1]
        return [
            o
            for o in self.objects.get(resource, [])
            if _matches(o["metadata"].get("labels", {}), selector)
        ]


_ENV = {
    "LOOM_FG_LOOM_URL": "http://loom.cell.svc:7777",
    "LOOM_FG_RELEASE": "loom",
    "LOOM_FG_SIDECAR_TOKEN": "s3cret-token",
    "POD_NAMESPACE": "cell",
    "LOOM_FG_CONTROL_PORT": "0",
    "LOOM_FG_EMBEDDER_PORT": "0",
    "LOOM_CH_PORT": "8443",
}


@pytest.fixture
def kube() -> _Kube:
    return _Kube(
        {
            "pods": [
                _pod("loom-web-a", "web", "10.0.0.1"),
                _pod("loom-web-b", "web", "10.0.0.2"),
                _pod("loom-workers-0", "workers", "10.0.0.3"),
            ]
        }
    )


@pytest.fixture
def cell(tmp_path: Path, kube: _Kube) -> Iterator[hosted.HostedDeployment]:
    d = hosted.HostedDeployment("run-1", tmp_path, _ENV, kube=kube)  # type: ignore[arg-type]
    try:
        yield d
    finally:
        d.control.stop()
        d.embedder.stop()
        d.proxies.close()


def _runner(d: hosted.HostedDeployment, tmp_path: Path) -> hosted.HostedRunner:
    row = rungs.RUNGS["1e8"]
    wl = Workload(7, {"A": d.url}, tmp_path, orgs=row.org_names("run-1"), bounded=True)
    return hosted.HostedRunner(d, wl, 7, row)


def _ack(d: hosted.HostedDeployment, group: str, pod: str, **state: Any) -> None:
    """A poll of `pod`'s sidecar of `group` that applied the group's current mode."""
    mode = (d.control._modes.get((group, pod)) or d.control._modes.get((group, "")) or {}).get(
        "mode", "pass"
    )
    poll = {"group": group, "pod": pod, "applied": d.control.generations[group], "mode": mode}
    d.control.poll({**poll, **state})


async def test_a_window_opens_once_the_last_running_pod_took_its_mode(
    cell: hosted.HostedDeployment, tmp_path: Path
) -> None:
    runner = _runner(cell, tmp_path)
    try:
        runner.marks = [("F2.outage", "open", time.time())]
        runner.opening = "F2.outage"
        task = asyncio.create_task(runner.set_mode("ch", "delay", match="INSERT", delay_s=60.0))
        await asyncio.sleep(0.1)
        for pod in ("loom-web-a", "loom-web-b"):
            _ack(cell, "ch", pod)
        await asyncio.sleep(0.5)
        assert not task.done()  # the workers pod has not taken it
        acked = time.time()
        _ack(cell, "ch", "loom-workers-0")
        await task
        assert runner.marks[0][:2] == ("F2.outage", "open") and runner.marks[0][2] >= acked
        assert runner.opening == ""
    finally:
        await runner.wl.client.close()


def test_the_hpa_floor_is_raised_while_a_fault_holds_and_put_back(
    cell: hosted.HostedDeployment, kube: _Kube
) -> None:
    hpa = {
        "metadata": {"name": "loom", "labels": _LABELS},
        "spec": {"minReplicas": 2},
        "status": {"currentReplicas": 5},
    }
    kube.objects["horizontalpodautoscalers"] = [hpa]
    path = "/apis/autoscaling/v2/namespaces/cell/horizontalpodautoscalers/loom"
    cell.pin_hpa()
    cell.pin_hpa()  # a second window keeps the first floor to put back
    cell.unpin_hpa()
    assert kube.calls == [
        ("PATCH", path, {"spec": {"minReplicas": 5}}),
        ("PATCH", path, {"spec": {"minReplicas": 5}}),
        ("PATCH", path, {"spec": {"minReplicas": 2}}),
    ]
    assert cell.pinned == {}


def test_a_stop_puts_back_each_workloads_count_and_the_export_at_the_start(
    cell: hosted.HostedDeployment, kube: _Kube
) -> None:
    kube.objects.update(
        {
            "pods": [],
            "deployments": [
                {
                    "metadata": {
                        "name": "loom",
                        "labels": {**_LABELS, "app.kubernetes.io/component": "web"},
                    },
                    "spec": {"replicas": 3},
                }
            ],
            "statefulsets": [
                {
                    "metadata": {
                        "name": "loom-workers",
                        "labels": {**_LABELS, "app.kubernetes.io/component": "workers"},
                    },
                    "spec": {"replicas": 2},
                }
            ],
            "cronjobs": [
                {"metadata": {"name": "loom-export", "labels": _LABELS}, "spec": {"suspend": False}}
            ],
        }
    )
    web = "/apis/apps/v1/namespaces/cell/deployments/loom/scale"
    workers = "/apis/apps/v1/namespaces/cell/statefulsets/loom-workers/scale"
    export = "/apis/batch/v1/namespaces/cell/cronjobs/loom-export"
    cell.stop_loom()
    assert kube.calls == [
        ("PATCH", web, {"spec": {"replicas": 0}}),
        ("PATCH", workers, {"spec": {"replicas": 0}}),
        ("PATCH", export, {"spec": {"suspend": True}}),
    ]
    kube.calls.clear()
    cell.start_loom()
    assert kube.calls == [
        ("PATCH", web, {"spec": {"replicas": 3}}),
        ("PATCH", workers, {"spec": {"replicas": 2}}),
        ("PATCH", export, {"spec": {"suspend": False}}),
    ]
    assert cell.scaled == {} and cell.suspended == {}


def test_the_reconcile_runs_as_a_job_built_from_the_workers_pod_template(
    cell: hosted.HostedDeployment, kube: _Kube
) -> None:
    probe = {"httpGet": {"path": "/healthz", "port": 7777}}
    template = {
        "metadata": {"labels": {"app.kubernetes.io/component": "workers"}},
        "spec": {
            "initContainers": [{"name": "fault-proxy-pg", "restartPolicy": "Always"}],
            "containers": [
                {
                    "name": "loom",
                    "args": ["serve"],
                    "readinessProbe": probe,
                    "livenessProbe": probe,
                    "volumeMounts": [{"name": "data"}, {"name": "pg-ca"}],
                }
            ],
            "volumes": [{"name": "pg-ca", "secret": {"secretName": "pg-ca"}}],
        },
    }
    kube.objects["statefulsets"] = [
        {
            "metadata": {
                "name": "loom-workers",
                "labels": {**_LABELS, "app.kubernetes.io/component": "workers"},
            },
            "spec": {"replicas": 1, "template": template},
        }
    ]
    name = "loom-fault-run-1-reconcile"
    jobs = "/apis/batch/v1/namespaces/cell/jobs"
    kube.answers[("GET", f"{jobs}/{name}")] = {"status": {"succeeded": 1}}
    kube.objects["pods"] = [{"metadata": {"name": f"{name}-x", "labels": {"job-name": name}}}]
    kube.answers[("GET", f"/api/v1/namespaces/cell/pods/{name}-x/log")] = "applied"
    assert cell.reconcile("2026-12-24T10:00:00.000000Z") == "applied"
    (job,) = [body for method, path, body in kube.calls if (method, path) == ("POST", jobs)]
    spec = job["spec"]["template"]["spec"]
    assert job["metadata"]["name"] == name and job["spec"]["backoffLimit"] == 0
    assert spec["restartPolicy"] == "Never"
    assert spec["initContainers"] == [{"name": "fault-proxy-pg", "restartPolicy": "Always"}]
    (loom,) = spec["containers"]
    assert not {"args", "readinessProbe", "livenessProbe"} & loom.keys()
    assert loom["command"][-1] == "2026-12-24T10:00:00.000000Z"
    assert "--apply" in loom["command"][2]
    # The claim template's volume is scratch; a volume of the pod's own stays.
    assert {"name": "data", "emptyDir": {}} in spec["volumes"]
    assert {"name": "pg-ca", "secret": {"secretName": "pg-ca"}} in spec["volumes"]
    assert ("DELETE", f"{jobs}/{name}", None) in kube.calls
    assert (cell.logs / "reconcile.log").read_text() == "applied"


def test_setup_refuses_a_cell_with_one_web_pod(
    cell: hosted.HostedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4, which needs the second, is the last fault: hours in."""
    monkeypatch.setattr(cell, "pg", lambda *_: 30)  # the workers-lease term, read before
    monkeypatch.setattr(cell, "pod_names", lambda _component: ["loom-web-a"])
    with pytest.raises(hosted.GateError, match="1 web pods, and F4 needs two"):
        cell.setup()


def test_setup_refuses_a_cell_that_can_scale_down_to_one_web_pod(
    cell: hosted.HostedDeployment, kube: _Kube, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writers stop before F4, so an idle cell can lose its second pod by then."""
    monkeypatch.setattr(cell, "pg", lambda *_: 30)
    hpa = {"metadata": {"name": "loom", "labels": _LABELS}, "spec": {"minReplicas": 1}}
    kube.objects["horizontalpodautoscalers"] = [hpa]
    with pytest.raises(hosted.GateError, match="raise its floor"):
        cell.setup()


async def test_f4_sends_its_erasures_alone_to_named_pods(
    cell: hosted.HostedDeployment, kube: _Kube, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All to the pod the kill deletes, but the second contended one, since two requests to
    one pod can meet the same process, which runs one saga at a time; the quiet ones once
    both contended sagas are registered."""
    runner = _runner(cell, tmp_path)
    sent: list[tuple[str, str, str | None]] = []
    order, pods_of = [], cell.eraser_pods

    def choose() -> Any:
        order.append("choose")
        return pods_of()

    # The floors go up first, so no named pod is scaled away before its kill.
    monkeypatch.setattr(cell, "pin_hpa", lambda: order.append("pin"))
    monkeypatch.setattr(cell, "eraser_pods", choose)

    def erase(scope_type: str, org: str, value: str, **kw: Any) -> None:
        sent.append((scope_type, org, kw.get("server")))

    async def registered() -> dict[str, str]:
        assert [server for _, _, server in sent] == ["eraser", "eraser 2"]
        return {}

    monkeypatch.setattr(runner, "_erase", erase)
    contended: list[tuple[str, str]] = []

    async def contend(scope_type: str, org: str, _value: str) -> None:
        contended.append((scope_type, org))

    monkeypatch.setattr(runner, "_registered_sagas", registered)
    monkeypatch.setattr(runner, "_contend", contend)
    try:
        await runner.erase_f4()
        assert runner.eraser == "loom-web-a" and order == ["pin", "choose"]
        pods = {"eraser": "http://10.0.0.1:7777", "eraser 2": "http://10.0.0.2:7777"}
        assert runner.wl.named == pods
        assert runner.wl.urls == {"A": cell.url}
        assert {runner.wl.url() for _ in range(50)} == {cell.url}
        assert runner.wl.url("eraser") == "http://10.0.0.1:7777"
        orgs = {runner.wl.org(org) for _, org, _, _ in schedule.F4_SCOPES}
        assert sent and {org for _, org, _ in sent} == orgs <= set(runner.wl.orgs)
        assert [server for _, _, server in sent] == ["eraser", "eraser 2", *["eraser"] * 5]
        await asyncio.gather(*runner.background)
        org = runner.wl.org("fg-a")
        assert contended == [("user_id", org), ("namespace", org)]
        await runner.delete_eraser_pod()
        assert ("DELETE", "/api/v1/namespaces/cell/pods/loom-web-a", None) in kube.calls
        assert runner.wl.url("eraser") == runner.wl.url("eraser 2") == cell.url
    finally:
        await runner.wl.client.close()


async def test_f3s_sender_is_a_running_pod_holding_an_insert(
    cell: hosted.HostedDeployment, tmp_path: Path
) -> None:
    runner = _runner(cell, tmp_path)
    try:
        # A pod deleted since still shows the hold it last reported.
        cell.control.poll({"group": "ch", "pod": "loom-web-gone", "applied": 0, "held": True})
        _ack(cell, "ch", "loom-web-a", held=False)
        task = asyncio.create_task(runner.until_held())
        await asyncio.sleep(0.8)
        assert not task.done()
        _ack(cell, "ch", "loom-web-b", held=True)
        await asyncio.wait_for(task, 5)
        assert runner.stopped == "loom-web-b"
    finally:
        await runner.wl.client.close()


async def test_f3_heals_after_the_delay_its_sender_was_given(
    cell: hosted.HostedDeployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """release_sender passes the sender at `stopped_s`, then waits out the delay
    delay_sender set, for a request held just before the pass."""
    runner = _runner(cell, tmp_path)
    runner.stopped = "loom-web-b"
    events: list[tuple[str, Any]] = []
    real_sleep = asyncio.sleep

    async def set_mode(group: str, mode: str, **_: Any) -> None:
        events.append(("mode", (group, mode)))

    async def sleep(s: float) -> None:
        events.append(("sleep", s))
        await real_sleep(0)

    monkeypatch.setattr(runner, "set_mode", set_mode)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    try:
        await runner.delay_sender(90.0)
        await runner.release_sender(30.0)
        passed = events.index(("mode", ("pg", "pass")))
        assert events[passed - 1][1] == pytest.approx(30.0, abs=1)
        assert sum(s for kind, s in events[passed + 1 :] if kind == "sleep") >= 90.0
    finally:
        await runner.wl.client.close()


def test_f3s_hosted_budget_outlasts_each_of_its_waits_run_to_its_bound() -> None:
    """A step past its bound fails the run itself, so F3 overruns only past every bound:
    until_held's wait, four sidecar mode changes (the hold, the pass and the delay of
    delay_sender, the release's pass), the sender's stop, the delay a request held at
    the release still waits and the time it takes to go upstream."""
    (f3,) = [p for p in schedule.hosted(7, 30.0, 30) if p.name == "F3"]
    args = {s.name: s.args for s in f3.steps}
    worst = (
        schedule.HELD_S
        + 4 * hosted.ACK_S
        + args["release_sender"]["stopped_s"]
        + args["delay_sender"]["delay_s"]
        + hosted.UPSTREAM_S
    )
    assert f3.budget_min * 60 >= worst


async def test_f5_ends_at_a_new_lease_term_not_at_the_deleted_pods_name(
    cell: hosted.HostedDeployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workers are a StatefulSet: the replacement pod runs under the deleted one's name
    while the dead process's lease is still live."""
    (f5,) = [p for p in schedule.hosted(7, 30.0, 30) if p.name == "F5"]
    assert f5.steps[-1].name == "wait_new_term"
    terms = ["7", "7", "7", "8"]
    monkeypatch.setattr(cell, "holder", lambda: "loom-workers-0")
    monkeypatch.setattr(cell, "lease_term", lambda: terms.pop(0))
    monkeypatch.setattr(cell, "delete_pod", lambda name: None)
    runner = _runner(cell, tmp_path)
    try:
        with idle_time(asyncio.get_running_loop(), ManualClock()):
            await runner.delete_holder_pod()
            await runner.wait_new_term()
    finally:
        await runner.wl.client.close()
    assert terms == []


@pytest.mark.parametrize("held", [0, 3])
async def test_f5_reports_whether_a_delivery_was_held_at_the_kill(
    held: int, cell: hosted.HostedDeployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cell, "pg", lambda sql: held)
    runner = _runner(cell, tmp_path)
    try:
        runner.phase = "F5"
        with idle_time(asyncio.get_running_loop(), ManualClock()):
            await runner.until_delivery_pass()
    finally:
        await runner.wl.client.close()
    assert runner.report["faults"]["F5"]["delivery_held_at_kill"] is bool(held)


async def test_each_fault_reports_its_backlog_at_the_heal_also_when_the_writers_stop_first(
    cell: hosted.HostedDeployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner(cell, tmp_path)
    owed = {"now": 40}
    monkeypatch.setattr(cell, "owed", lambda orgs: owed["now"])
    try:
        runner.phase = "F7"
        runner.opened_at["F7"] = (time.time(), 50)
        await runner.healed("F7")  # owed no more than when it opened: drained
        await asyncio.wait_for(runner.drains[("F7", "F7")][1], 5)
        # F8 heals as the writers stop: its drain never ran.
        runner.phase = "F8"
        runner.opened_at["F8"] = (time.time(), 0)
        owed["now"] = 5000
        await runner.healed("F8")
        await runner.settle_drains()
        faults = runner.report["faults"]
        assert faults["F7"]["F7_backlog"].keys() == {"at_heal", "drain_s"}
        assert faults["F7"]["F7_backlog"]["at_heal"] == 40
        assert faults["F8"]["F8_backlog"] == {
            "at_heal": 5000,
            "drain": "still draining when the writers stopped",
        }
    finally:
        await runner.wl.client.close()


async def test_a_failover_waits_until_another_primary_answers(
    cell: hosted.HostedDeployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner(cell, tmp_path)
    cell.env.update({"LOOM_FG_PG_FAILOVER_URL": "https://provider/failover"})
    cell.env["LOOM_FG_PG_FAILOVER_TOKEN"] = "provider-token"
    client = httpx.AsyncClient

    def provider(**kw: Any) -> httpx.AsyncClient:
        answer = httpx.Response(202, json={"operation": "op-1"})
        return client(transport=httpx.MockTransport(lambda _: answer), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", provider)
    monkeypatch.setattr(hosted, "PRIMARY_POLL_S", 0.0)
    # The call answers at once; the old primary answers twice more, then none, then the new.
    answers = iter(["10.0.0.5 t1", "10.0.0.5 t1", "10.0.0.5 t1", "", "10.0.0.6 t2"])
    monkeypatch.setattr(cell, "primary", lambda: next(answers))
    runner.phase = "F1a"
    try:
        await runner.failover()
        fact = runner.report["faults"]["F1a"]["primary"]
        assert (fact["before"], fact["after"]) == ("10.0.0.5 t1", "10.0.0.6 t2")
        assert runner.report["faults"]["F1a"]["provider_answer"]["status"] == 202
        assert runner.switched > 0
        # A primary that never changes fails the run.
        monkeypatch.setattr(cell, "primary", lambda: "10.0.0.6 t2")
        monkeypatch.setattr(hosted, "FAILOVER_S", 0.0)
        with pytest.raises(GateError, match="still answered"):
            await runner.failover()
    finally:
        await runner.wl.client.close()


def test_the_embedders_processes_answer_on_one_port_and_share_the_mode() -> None:
    stub = StubEmbedder(processes=2)
    stub.start()
    try:
        body = {"input": ["a text", "fg:fg-a:1 a sentinel"], "model": "m"}
        with httpx.Client(base_url=stub.base_url, timeout=30.0, trust_env=False) as http:
            r = http.post("/embeddings", json=body)
            assert r.status_code == 200
            assert [len(d["embedding"]) for d in r.json()["data"]] == [DIM, DIM]
            stub.mode = "down"
            assert http.post("/embeddings", json=body).status_code == 503
    finally:
        stub.stop()


def test_a_bounded_ledger_keeps_every_read_a_read_check_faults(tmp_path: Path) -> None:
    wl = Workload(7, {"A": "http://a"}, tmp_path, orgs=("fg-a", "fg-b"), bounded=True)
    w = Write(1, "memory.set", "fg-a", "ns", "k", sent=time.time(), version=2)
    wl._record(w, Answer(200, {}))
    # fg-b's namespace "gone" erased, its completion seen by the gate before the reads were
    # sent.
    x = Write(2, "memory.set", "fg-b", "gone", "e", "fg:fg-b:2", sent=time.time(), version=1)
    wl._record(x, Answer(200, {}))
    e = Erasure(1, "namespace", "fg-b", "gone", x.answered + 0.1, t_done=x.answered + 0.2)
    wl.ledger.erasures.append(e)
    sent = time.time() + 1

    def read(
        rid: int, op: str, *hits: Hit, found: bool = True, status: int = 200, org: str = "fg-a"
    ) -> Read:
        asked = w.ident() if op == "memory.get" else None
        return Read(rid, op, org, sent, sent, status, hits=hits, asked=asked, found=found)

    newest, older = Hit("fg-a", "ns", "k", 2), Hit("fg-a", "ns", "k", 1)
    reads = [
        read(1, "memory.get", newest),
        read(2, "memory.get", older),
        read(3, "memory.get", found=False),
        read(4, "memory.search", newest),
        read(5, "memory.search", older),
        read(6, "memory.search", Hit("fg-a", "ns", "j", 1, sentinels=("fg:fg-b:9",))),
        read(7, "memory.get", older, status=503),
        # A search of fg-b serving the erased write's sentinel.
        read(8, "memory.search", Hit("fg-b", "gone", "e", 1, (x.sentinel,)), org="fg-b"),
    ]
    assert [r.id for r in reads if wl._judgeable(r)] == [2, 3, 5, 6, 8]
    every, kept = oracle.Report(), oracle.Report()
    oracle.during_reads(reads, [w, x], [e], every)
    oracle.during_reads([r for r in reads if wl._judgeable(r)], [w, x], [e], kept)
    assert "I2" in {v.invariant for v in every.violations}
    assert kept.violations == every.violations


def test_the_runs_orgs_wait_out_a_busy_router_and_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router's 503 (its placement rate) and the cell's 429 (its request limits) are
    asked again; any other refusal of the admin org stops the run, with what it said. The
    admin org's first request is not a platform admin's, which would place nothing."""
    wl = Workload(7, {"A": "http://a"}, tmp_path, orgs=("fg-a", "fg-b"))
    sent: list[tuple[str, str]] = []
    as_admin: set[tuple[str, bool]] = set()
    refusals = [Answer(503, {}), Answer(200, {}), Answer(429, {})]

    async def call(
        url: str, op: str, body: dict[str, Any], *, org: str, admin: bool = False
    ) -> Answer:
        sent.append((op, str(body.get("name") or org)))
        as_admin.add((op, admin))
        return refusals.pop(0) if refusals else Answer(200, {})

    async def now(_: float) -> None:
        return None

    monkeypatch.setattr(wl.client, "call", call)
    monkeypatch.setattr(asyncio, "sleep", now)
    asyncio.run(hosted.create_orgs(wl, "http://a", "fg-admin"))
    assert sent[:5] == [
        ("namespace.list", "fg-admin"),
        ("namespace.list", "fg-admin"),
        ("org.create", "fg-a"),
        ("org.create", "fg-a"),
        ("org.create", "fg-b"),
    ]
    assert {("namespace.list", False), ("org.create", True)} <= as_admin
    assert ("namespace.list", True) not in as_admin
    for final in (Answer(404, {}, code="ORG_NOT_FOUND"), Answer(503, {}, code="TENANCY_REFUSED")):
        sent.clear()
        refusals = [final]
        with pytest.raises(GateError, match=f"first request of fg-admin.*{final.code}"):
            asyncio.run(hosted.create_orgs(wl, "http://a", "fg-admin"))
        assert len(sent) == 1
