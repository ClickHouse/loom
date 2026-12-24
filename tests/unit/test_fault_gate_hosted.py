"""The hosted fault gate's wiring: it refuses to start without each endpoint and credential
it needs, the workflow is dispatch only with a rung of rungs.py, and the gate's Job, its
Service and the chart's faultProxy values the workflow sets name the same account, ports
and labels."""

from __future__ import annotations

import re
from typing import Any

import yaml

from scripts.gates.testsupport.fault_gate import hosted, rungs
from server.core import paths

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
    margin = int(job["env"]["MARGIN_MIN"])
    for row in rungs.RUNGS.values():
        if row.job_timeout_min is not None:
            assert row.job_timeout_min.value + margin < job["timeout-minutes"], row.name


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
        text = text.replace(f"${{{name}}}", "1" if name == "DEADLINE_S" else f"v-{name.lower()}")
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
