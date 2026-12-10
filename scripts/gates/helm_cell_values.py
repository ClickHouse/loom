#!/usr/bin/env python3
"""Render the chart with the cell overlay (`values-cell.yaml`) and check what it
configures: with `workers.keepsMirrors` the web pods clone no git mirror and every other
pod keeps the defaults; the settings file holds the cell's values, each a setting the
build has (an unknown key would only be logged and ignored); without the value no pod
renders the mirror switches; and the chart refuses keepsMirrors without workers pods,
and the switches set anywhere beside it.

    python -m scripts.gates.helm_cell_values

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import CHART, EVERYTHING, REQUIRED, loom_pods, render, sets

ROOT = CHART.parents[2]
EKS = ("-f", str(CHART / "values-eks.yaml"))
CLOUD = (*EKS, "-f", str(CHART / "values-clickhouse-cloud.yaml"))
CELL = (*CLOUD, "-f", str(CHART / "values-cell.yaml"))
WEB = "Deployment/loom"
MIRRORS = ("LOOM_CODE_MIRROR_WARMUP", "LOOM_CODE_HISTORY_CLONE_ON_READ")
CELL_SETTINGS = {
    "knowledge_vector_index_max_namespaces_per_org": 1,
    "document_object_store": "s3",
    "self_signup": "off",
    "self_signup_new_org": False,
}


def mirror_env(pod: dict[str, Any]) -> dict[str, Any]:
    spec = pod["spec"]
    return {
        e["name"]: e.get("value")
        for c in spec.get("containers", []) + spec.get("initContainers", [])
        for e in c.get("env", [])
        if e["name"] in MIRRORS
    }


def settings_file(docs: list[dict[str, Any]]) -> str:
    """The settings file the pods mount (templates/settings-file.yaml)."""
    (text,) = [
        d["data"]["loom.yaml"]
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "loom-settings"
    ]
    return text


def cell_settings_file() -> str:
    return settings_file(render(*CELL))


def check_only_web_pods_clone_no_mirror(docs: list[dict[str, Any]], what: str) -> None:
    pods = loom_pods(docs)
    assert WEB in pods and "StatefulSet/loom-workers" in pods, f"{what}: {sorted(pods)}"
    for name, pod in pods.items():
        want = dict.fromkeys(MIRRORS, "false") if name == WEB else {}
        assert mirror_env(pod) == want, (what, name, mirror_env(pod))


def check_no_pod_has_mirror_switches(docs: list[dict[str, Any]], what: str) -> None:
    for name, pod in loom_pods(docs).items():
        assert not mirror_env(pod), (what, name, mirror_env(pod))


def check_cell_settings() -> None:
    settings = yaml.safe_load(cell_settings_file())["settings"]
    for key, want in CELL_SETTINGS.items():
        assert settings.get(key) == want, (key, settings.get(key))
    assert settings.get("document_s3_bucket"), "document_object_store s3 needs a bucket"
    assert "oidc_jit_org_mode" not in settings, settings
    # The schema is generated from the Settings fields (make lint checks it is current).
    schema = json.loads((ROOT / "schemas" / "loom-settings.schema.json").read_text())
    unknown = set(settings) - set(schema["properties"]["settings"]["properties"])
    assert not unknown, f"no setting is named {sorted(unknown)}"


def refused(want: str, *args: str) -> None:
    cmd = ["helm", "template", "loom", str(CHART), *CELL, *sets(*REQUIRED)]
    done = subprocess.run([*cmd, *args], capture_output=True, text=True)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def main() -> None:
    check_only_web_pods_clone_no_mirror(render(*CELL, *sets(*EVERYTHING)), "cell")
    # The value is not tied to the Postgres authority: a ClickHouse-only release takes it too.
    on = sets("workers.enabled=true", "workers.keepsMirrors=true", *EVERYTHING)
    check_only_web_pods_clone_no_mirror(render(*on), "clickhouse-only")
    check_cell_settings()
    check_no_pod_has_mirror_switches(render(*sets(*EVERYTHING)), "defaults")
    check_no_pod_has_mirror_switches(render(*CLOUD, *sets(*EVERYTHING)), "cloud")
    refused("workers.keepsMirrors needs workers.enabled", *sets("workers.enabled=false"))
    for name in MIRRORS:
        want = f"set {name} through workers.keepsMirrors"
        refused(f"{want}, not env", *sets(f"env.{name}=true"))
        refused(f"{want}, not secrets.extra", *sets(f"secrets.extra.{name}=true"))
        refused(f"{want}, not extraEnv", *sets(f"extraEnv[0].name={name}", "extraEnv[0].value=x"))
        field = name.removeprefix("LOOM_").lower()
        refused(
            f"set {field} through workers.keepsMirrors, not settingsFile",
            *sets(f"settingsFile.{field}=true"),
        )
    print("cell values: only the workers pods keep git mirrors; the cell's settings exist")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"cell values: {e}")
