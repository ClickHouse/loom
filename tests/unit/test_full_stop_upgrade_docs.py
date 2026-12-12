"""The upgrade from v1.4.2 to the release after it is a full stop: the rules page names
the exception, the operator pages point to its steps, and the Helm commands of those steps
name what the chart renders (docs/operations/upgrades.md, "The full stop from v1.4.2")."""

from __future__ import annotations

import re
import shlex
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scripts.gates.helm_metadata_egress import EVERYTHING, sets
from scripts.gates.helm_workers import objects, render

ROOT = Path(__file__).resolve().parents[2]
STEPS = "upgrades.md#the-full-stop-from-v142"
KINDS = {"deploy": "Deployment", "statefulset": "StatefulSet", "cronjob": "CronJob"}


def _section(path: str, heading: str) -> str:
    page = (ROOT / path).read_text()
    return page.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


def test_the_rules_page_names_the_full_stop_before_the_rules() -> None:
    page = (ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    heading = "## The release after v1.4.2 needs a full stop"
    assert page.index(heading) < page.index("## The rules")
    section = " ".join(_section("docs/architecture/rolling-upgrades.md", heading).split())
    assert section.startswith("Every v1.4.2 web and workers process stops before")
    assert f"(../operations/{STEPS})" in section


def test_the_operator_pages_point_to_the_full_stop() -> None:
    procedure = _section("docs/operations/upgrades.md", "## Upgrade procedure")
    assert "(#the-full-stop-from-v142)" in procedure.split("\n1. ", 1)[0]
    helm = _section("docs/operations/kubernetes.md", "## Upgrades and scaling")
    assert f"(./{STEPS})" in helm
    assert f"(./{STEPS})" in _section("docs/operations/deployment.md", "## Zero-downtime pair")


def _kubectl() -> list[list[str]]:
    """The full stop's kubectl commands, each without its `-n <namespace>`."""
    section = _section("docs/operations/upgrades.md", "## The full stop from v1.4.2")
    lines = "".join(re.findall(r"```bash\n(.*?)```", section, re.S)).splitlines()
    commands = [shlex.split(line) for line in lines if line.lstrip().startswith("kubectl")]
    return [args[:1] + args[3:] if args[1] == "-n" else args for args in commands]


def _named(args: list[str]) -> Iterator[str]:
    for i, arg in enumerate(args):
        kind, _, name = arg.partition("/")
        if kind in KINDS:
            yield f"{KINDS[kind]}/{name or args[i + 1]}"


def _selects(selector: str, labels: dict[str, str]) -> bool:
    terms = re.findall(r"([\w./-]+) in \(([^)]*)\)|([\w./-]+)=([\w.-]+)", selector)
    return all(
        labels.get(key) in values.split(",") if key else labels.get(name) == value
        for key, values, name, value in terms
    )


def _pod_labels(obj: dict[str, Any]) -> dict[str, str]:
    if obj["kind"] == "Pod":
        return dict(obj["metadata"]["labels"])
    spec = obj["spec"]["jobTemplate"]["spec"] if obj["kind"] == "CronJob" else obj["spec"]
    return dict(spec["template"]["metadata"]["labels"])


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_helm_stop_names_what_the_chart_renders() -> None:
    rendered = objects(render(*sets(*EVERYTHING)))
    pods = {
        name: _pod_labels(obj)
        for name, obj in rendered.items()
        if obj["kind"] in ("Deployment", "StatefulSet", "Job", "CronJob", "Pod")
    }
    commands = _kubectl()
    selected: dict[str, set[str]] = {}
    for args in commands:
        for name in _named(args):
            assert name in rendered, f"{shlex.join(args)}: no {name} in the chart"
        if "-l" in args:
            selector = args[args.index("-l") + 1]
            selected[args[1]] = {
                name for name, labels in pods.items() if _selects(selector, labels)
            }
    # Scaling the workers StatefulSet down deletes their claims, so the steps orphan it.
    workers = rendered["StatefulSet/loom-workers"]["spec"]
    assert workers["persistentVolumeClaimRetentionPolicy"]["whenScaled"] == "Delete"
    assert ["kubectl", "delete", "statefulset", "loom-workers", "--cascade=orphan"] in commands
    assert not [a for a in commands if a[1] == "scale" and "StatefulSet/loom-workers" in _named(a)]
    assert selected == {
        "delete": {"StatefulSet/loom-workers"},
        "get": {"Deployment/loom", "StatefulSet/loom-workers"},
    }
