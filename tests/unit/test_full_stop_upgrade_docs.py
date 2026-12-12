"""The Helm steps of the full stop from 1.4 (docs/operations/upgrades.md) name objects
and labels the chart renders."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates.helm_metadata_egress import EVERYTHING, sets
from scripts.gates.helm_workers import objects, render


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_full_stop_names_what_the_chart_renders() -> None:
    rendered = objects(render(*sets(*EVERYTHING)))
    web = rendered["Deployment/loom"]["spec"]
    workers = rendered["StatefulSet/loom-workers"]["spec"]
    cronjob = rendered["CronJob/loom-analytics-export"]["spec"]
    export = cronjob["jobTemplate"]["spec"]
    for spec, component in ((web, "web"), (workers, "workers"), (export, "analytics-export")):
        labels = spec["template"]["metadata"]["labels"]
        assert labels["app.kubernetes.io/instance"] == "loom", component
        assert labels["app.kubernetes.io/component"] == component
    # The rollback's server Job, made from the web pod's spec, is reached on this port.
    container = web["template"]["spec"]["containers"][0]
    assert 7777 in {port["containerPort"] for port in container["ports"]}
    # A scale-down would delete the workers' claims, so the steps orphan the StatefulSet.
    assert workers["persistentVolumeClaimRetentionPolicy"]["whenScaled"] == "Delete"
    # The steps resume the export by hand, since an upgrade or rollback leaves `suspend` as
    # it is, and export again the days a stop past this deadline skipped.
    assert "suspend" not in cronjob
    assert cronjob["startingDeadlineSeconds"] == 3600
