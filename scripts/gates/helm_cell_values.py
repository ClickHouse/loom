#!/usr/bin/env python3
"""Render the chart with the cell overlay (`values-cell.yaml`), over the EKS and Cloud
overlays and over the EKS one alone, and check what it configures: with
`cache.cloneMirrors` false the web pods clone no git mirror and every other Loom pod keeps
the defaults; the settings file holds the cell's values, each a setting the build has (an
unknown key would only be logged and ignored), with no bucket until the install names one,
and the vector settings of a Postgres cell (P2's coded layout and its hold) only with
`postgres.host`;
without the value no pod renders the mirror switches; and the chart refuses the value
without workers pods, and the switches set anywhere beside it.

    python -m scripts.gates.helm_cell_values

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import (
    CHART,
    EVERYTHING,
    LOOM_PODS,
    REQUIRED,
    loom_pods,
    render,
    sets,
)

ROOT = CHART.parents[2]
EKS = ("-f", str(CHART / "values-eks.yaml"))
CLOUD = (*EKS, "-f", str(CHART / "values-clickhouse-cloud.yaml"))
CELL_FILE = ("-f", str(CHART / "values-cell.yaml"))
CELL = (*CLOUD, *CELL_FILE)
CLICKHOUSE_ONLY_CELL = (*EKS, *CELL_FILE)
BUCKET = "ci"
WEB = "Deployment/loom"
MIRRORS = ("LOOM_CODE_MIRROR_WARMUP", "LOOM_CODE_HISTORY_CLONE_ON_READ")
CELL_SETTINGS = {
    "knowledge_vector_index_max_namespaces_per_org": 1,
    "document_object_store": "s3",
    "document_s3_bucket": BUCKET,
    "self_signup": "off",
    "self_signup_new_org": False,
}
# postgres.settingsFile: a cell of the ClickHouse authority keeps the defaults.
POSTGRES_CELL_SETTINGS = {
    "vector_codec_required": True,
    "vector_search_quantized_codes": False,
    "namespace_scan_ceiling_rows": 25000,
}


def mirror_env(pod: dict[str, Any]) -> dict[str, Any]:
    spec = pod["spec"]
    return {
        e["name"]: e.get("value")
        for c in spec.get("containers", []) + spec.get("initContainers", [])
        for e in c.get("env", [])
        if e["name"] in MIRRORS
    }


def bucket_set(bucket: str = BUCKET) -> str:
    return f"settingsFile.document_s3_bucket={bucket}"


def cell_settings_file(overlays: tuple[str, ...] = CELL, bucket: str = BUCKET) -> str:
    """The settings file the pods mount (templates/settings-file.yaml), with the bucket
    the install names ("" for none)."""
    named = sets(bucket_set(bucket)) if bucket else ()
    (text,) = [
        d["data"]["loom.yaml"]
        for d in render(*overlays, *named)
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "loom-settings"
    ]
    return str(text)


def check_only_web_pods_clone_no_mirror(docs: list[dict[str, Any]], what: str) -> None:
    pods = loom_pods(docs)
    assert set(pods) >= LOOM_PODS, f"{what}: found only {sorted(pods)}"
    for name, pod in pods.items():
        want = dict.fromkeys(MIRRORS, "false") if name == WEB else {}
        assert mirror_env(pod) == want, (what, name, mirror_env(pod))


def check_no_pod_has_mirror_switches(docs: list[dict[str, Any]], what: str) -> None:
    pods = loom_pods(docs)
    assert set(pods) >= LOOM_PODS, f"{what}: found only {sorted(pods)}"
    for name, pod in pods.items():
        assert not mirror_env(pod), (what, name, mirror_env(pod))


def check_cell_settings(overlays: tuple[str, ...]) -> None:
    settings = yaml.safe_load(cell_settings_file(overlays))["settings"]
    for key, want in CELL_SETTINGS.items():
        assert settings.get(key) == want, (key, settings.get(key))
    postgres = overlays == CELL
    for key, want in POSTGRES_CELL_SETTINGS.items():
        assert settings.get(key) == (want if postgres else None), (overlays, key, settings.get(key))
    # The schema is generated from the Settings fields (make lint checks it is current).
    schema = json.loads((ROOT / "schemas" / "loom-settings.schema.json").read_text())
    unknown = set(settings) - set(schema["properties"]["settings"]["properties"])
    assert not unknown, f"no setting is named {sorted(unknown)}"


def check_no_postgres_cell_settings(overlays: tuple[str, ...], what: str) -> None:
    """Without the cell overlay no render sets P2's vector values."""
    (text,) = [
        d["data"]["loom.yaml"]
        for d in render(*overlays)
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "loom-settings"
    ]
    settings = yaml.safe_load(text)["settings"] or {}
    assert not set(settings) & set(POSTGRES_CELL_SETTINGS), (what, settings)


def check_bucket_left_to_the_install() -> None:
    """The overlay names no bucket, so a cell that does not set one refuses to start."""
    settings = yaml.safe_load(cell_settings_file(bucket=""))["settings"]
    assert settings["document_s3_bucket"] == "", settings["document_s3_bucket"]


def refused(want: str, *args: str) -> None:
    cmd = ["helm", "template", "loom", str(CHART), *CELL, *sets(*REQUIRED, bucket_set())]
    done = subprocess.run([*cmd, *args], capture_output=True, text=True)
    assert done.returncode != 0, f"the chart accepted {args}"
    assert want in done.stderr, f"unexpected refusal for {args}: {done.stderr}"


def main() -> None:
    for what, overlays in (("cell", CELL), ("clickhouse-only cell", CLICKHOUSE_ONLY_CELL)):
        docs = render(*overlays, *sets(bucket_set(), *EVERYTHING))
        check_only_web_pods_clone_no_mirror(docs, what)
        check_cell_settings(overlays)
    check_bucket_left_to_the_install()
    check_no_postgres_cell_settings((), "defaults")
    check_no_postgres_cell_settings(CLOUD, "cloud")
    for key in POSTGRES_CELL_SETTINGS:
        refused(
            f"set {key} in settingsFile or postgres.settingsFile, not both",
            *sets(f"settingsFile.{key}=1"),
        )
    on = sets("cache.cloneMirrors=false", *EVERYTHING)
    check_only_web_pods_clone_no_mirror(render(*on), "the value alone")
    check_no_pod_has_mirror_switches(render(*sets(*EVERYTHING)), "defaults")
    check_no_pod_has_mirror_switches(render(*EKS, *sets(*EVERYTHING)), "eks")
    check_no_pod_has_mirror_switches(render(*CLOUD, *sets(*EVERYTHING)), "cloud")
    refused("cache.cloneMirrors false needs workers.enabled", *sets("workers.enabled=false"))
    for name in MIRRORS:
        want = f"set {name} through cache.cloneMirrors"
        refused(f"{want}, not env", *sets(f"env.{name}=true"))
        refused(f"{want}, not secrets.extra", *sets(f"secrets.extra.{name}=true"))
        refused(f"{want}, not extraEnv", *sets(f"extraEnv[0].name={name}", "extraEnv[0].value=x"))
        field = name.removeprefix("LOOM_").lower()
        refused(
            f"set {field} through cache.cloneMirrors, not settingsFile",
            *sets(f"settingsFile.{field}=true"),
        )
    print(
        "cell values: only the workers pods clone git mirrors; the cell's settings exist, "
        "the vector ones with postgres.host only"
    )


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"cell values: {e}")
