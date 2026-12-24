"""Render the chart's `faultProxy` block, which only a test cell turns on, and check it.

    python -m scripts.gates.helm_fault_proxy

Off (the default), the render names no fault proxy anywhere, also for a release whose
values predate the block. On, the web and workers pods carry the sidecars as native
sidecars, Postgres's only with postgres.host, map postgres.host to the pod in hostAliases,
and give Loom LOOM_CH_HOST, LOOM_CH_PORT and LOOM_CH_SECURE at the ClickHouse sidecar; the
hook Jobs, the analytics export and the test pod keep the stores' own addresses; and the
gate's account gets the Role hosted.py's calls need, no more. The same holds for a chart
whose values hold no block, as `helm upgrade --reuse-values` renders a release installed
before it. Each value the block needs is refused by name when missing.

Needs Helm on PATH and PyYAML.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import CHART, EVERYTHING, loom_pods, required, sets

POSTGRES = (
    "postgres.host=pg.example.com",
    "postgres.passwordSecret.name=pg",
    "postgres.caSecret.name=pg-ca",
)
ON = (
    "faultProxy.enabled=true",
    "faultProxy.image.repository=registry.example.com/loom-fault-proxy",
    "faultProxy.image.tag=ci",
    "faultProxy.controlUrl=http://loom-fault-gate:8790",
    "faultProxy.tokenSecret.name=fault-proxy",
    "faultProxy.gateServiceAccount=loom-fault-gate",
)
SIDECARS = {"Deployment/loom", "StatefulSet/loom-workers"}
CH_PORT = "18123"
# What hosted.py does through the Kubernetes API: (apiGroup, resource) -> verbs.
RULES = {
    ("apps", "deployments"): {"list"},
    ("apps", "statefulsets"): {"list"},
    ("apps", "deployments/scale"): {"patch"},
    ("apps", "statefulsets/scale"): {"patch"},
    ("batch", "cronjobs"): {"list", "patch"},
    ("batch", "jobs"): {"create", "get", "delete"},
    ("", "pods"): {"list", "delete"},
    ("", "pods/log"): {"get"},
    ("autoscaling", "horizontalpodautoscalers"): {"list", "patch"},
}


def _env(container: dict[str, Any]) -> dict[str, str]:
    names = [e["name"] for e in container.get("env", [])]
    assert len(names) == len(set(names)), f"{container['name']}: a name renders twice: {names}"
    return {e["name"]: e.get("value", "") for e in container.get("env", [])}


def _sidecars(pod: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        c["name"]: c
        for c in pod["spec"].get("initContainers", [])
        if c["name"].startswith("fault-proxy-")
    }


def check_off() -> None:
    for what, args in (
        ("default", sets(*EVERYTHING)),
        ("postgres", sets(*EVERYTHING, *POSTGRES)),
        ("values without the block", sets(*EVERYTHING, "faultProxy=null")),
    ):
        done = subprocess.run(
            ["helm", "template", "loom", str(CHART), *required(*args), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, f"{what}: {done.stderr}"
        named = [w for w in ("fault-proxy", "fault-gate", "hostAliases") if w in done.stdout]
        assert not named, f"{what}: the render names {named}"
    print("off: no fault proxy in the render")


def _render(chart: Path, *args: str) -> list[dict[str, Any]]:
    cmd = ["helm", "template", "loom", str(chart), *required(*args), *args]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, f"helm template {' '.join(args)}: {done.stderr}"
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def check_on(*, postgres: bool, chart: Path = CHART) -> None:
    docs = _render(chart, *sets(*EVERYTHING, *ON, *(POSTGRES if postgres else ())))
    pods = loom_pods(docs)
    assert SIDECARS <= pods.keys(), pods.keys()
    groups = {"fault-proxy-ch", "fault-proxy-pg"} if postgres else {"fault-proxy-ch"}
    for name, pod in pods.items():
        sidecars = _sidecars(pod)
        env = _env(pod["spec"]["containers"][0])
        if name not in SIDECARS:
            assert not sidecars and "hostAliases" not in pod["spec"], name
            assert env.get("LOOM_CH_HOST", "ch") == "ch", f"{name}: {env.get('LOOM_CH_HOST')}"
            continue
        assert sidecars.keys() == groups, f"{name}: {sorted(sidecars)}"
        assert {k: env[k] for k in ("LOOM_CH_HOST", "LOOM_CH_PORT", "LOOM_CH_SECURE")} == {
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": CH_PORT,
            "LOOM_CH_SECURE": "false",
        }, name
        ch = _env(sidecars["fault-proxy-ch"])
        assert (
            ch["FAULT_PROXY_LISTEN_PORT"],
            ch["FAULT_PROXY_UPSTREAM"],
            ch["FAULT_PROXY_TLS"],
        ) == (
            CH_PORT,
            "ch:8443",
            "true",
        ), f"{name}: {ch}"
        # Only the Postgres name is the pod's own in the hosts file.
        assert "FAULT_PROXY_RESOLVER" not in ch, f"{name}: {ch}"
        for sidecar in sidecars.values():
            e = _env(sidecar)
            assert sidecar["restartPolicy"] == "Always", f"{name}: {sidecar['name']} is no sidecar"
            assert sidecar["image"] == "registry.example.com/loom-fault-proxy:ci"
            assert e["FAULT_PROXY_POLL_URL"] == "http://loom-fault-gate:8790"
            assert sidecar["securityContext"]["readOnlyRootFilesystem"] is True
            assert sidecar["resources"]["limits"]["memory"], f"{name}: {sidecar['resources']}"
        token = [v for v in pod["spec"]["volumes"] if v["name"] == "fault-proxy-token"]
        assert token and token[0]["secret"] == {
            "secretName": "fault-proxy",
            "items": [{"key": "token", "path": "token"}],
        }, name
        if postgres:
            pg = _env(sidecars["fault-proxy-pg"])
            assert (
                pg["FAULT_PROXY_LISTEN_PORT"],
                pg["FAULT_PROXY_UPSTREAM"],
                pg["FAULT_PROXY_RESOLVER"],
            ) == ("5432", "pg.example.com:5432", "resolv.conf"), f"{name}: {pg}"
            assert pod["spec"]["hostAliases"] == [
                {"ip": "127.0.0.1", "hostnames": ["pg.example.com"]}
            ], name
        else:
            assert "hostAliases" not in pod["spec"], name
    objects = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    assert ("ServiceAccount", "loom-fault-gate") in objects
    role = objects[("Role", "loom-fault-gate")]
    rules: dict[tuple[str, str], set[str]] = {}
    for rule in role["rules"]:
        for group in rule["apiGroups"]:
            for resource in rule["resources"]:
                rules.setdefault((group, resource), set()).update(rule["verbs"])
    assert rules == RULES, f"the gate's Role grants {rules}"
    binding = objects[("RoleBinding", "loom-fault-gate")]
    assert binding["roleRef"]["name"] == "loom-fault-gate"
    assert [(s["kind"], s["name"]) for s in binding["subjects"]] == [
        ("ServiceAccount", "loom-fault-gate")
    ]
    print(f"on{' with postgres.host' if postgres else ''}: sidecars on {sorted(SIDECARS)}")


def check_on_without_defaults() -> None:
    """The block on in a chart whose values hold none of it, as an upgrade with
    --reuse-values of a release installed before the block renders: its defaults hold."""
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "loom"
        shutil.copytree(CHART, chart)
        values = yaml.safe_load((chart / "values.yaml").read_text())
        del values["faultProxy"]
        (chart / "values.yaml").write_text(yaml.safe_dump(values))
        check_on(postgres=True, chart=chart)
    print("on without the block's defaults: the same render")


def check_dev_clickhouse() -> None:
    docs = _render(CHART, *sets("devClickhouse.enabled=true", "workers.enabled=true", *ON))
    for name in SIDECARS:
        ch = _env(_sidecars(loom_pods(docs)[name])["fault-proxy-ch"])
        assert ch["FAULT_PROXY_UPSTREAM"] == "loom-clickhouse:8123", ch
        assert ch["FAULT_PROXY_TLS"] == "false", ch
    print("dev ClickHouse: the sidecar dials it in plain HTTP")


def check_refused() -> None:
    for value, want in (
        ("faultProxy.image.repository=", "needs faultProxy.image.repository"),
        ("faultProxy.image.tag=", "needs faultProxy.image.tag or faultProxy.image.digest"),
        ("faultProxy.controlUrl=", "needs faultProxy.controlUrl"),
        ("faultProxy.tokenSecret.name=", "needs faultProxy.tokenSecret.name"),
        ("faultProxy.gateServiceAccount=", "needs faultProxy.gateServiceAccount"),
    ):
        args = sets(*ON, value)
        done = subprocess.run(
            ["helm", "template", "loom", str(CHART), *required(*args), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode != 0, f"the chart accepted {value}"
        assert want in done.stderr, f"{value}: {done.stderr}"
    print("refused: each missing value by name")


def main() -> None:
    check_off()
    check_on(postgres=True)
    check_on(postgres=False)
    check_on_without_defaults()
    check_dev_clickhouse()
    check_refused()
    print("Helm fault proxy contract passed")


if __name__ == "__main__":
    main()
