"""Run the chart's code-index fleet rules (the `loom-code-tiers` group of
deploy/helm/loom/templates/prometheusrule.yaml, rendered at the chart's default values)
under `promtool test rules`: each case feeds the series the gauges export and names the
alerts it must fire, with the count each summary carries, or none.

    python -m scripts.gates.code_tier_promtool

Needs `helm` and promtool on PATH, and PyYAML."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from scripts.gates.helm_metadata_egress import render

GROUP = "loom-code-tiers"
EVAL = "80m"  # each case's series step at 60m, so a 15m or 30m `for` has run by then


def _series(name: str, labels: dict[str, str], values: str) -> dict[str, str]:
    body = ",".join(f'{k}="{v}"' for k, v in {"instance": "web-1", **labels}.items())
    return {"series": f"{name}{{{body}}}", "values": values}


def _steady(n: int) -> str:
    return f"{n}x120"


def _step(before: int, after: int) -> str:
    return f"{before}x60 {after}x60"


def failing(
    n: int | str, kind: str, owner: str, severity: str = "warn", **kw: str
) -> dict[str, str]:
    values = n if isinstance(n, str) else _steady(n)
    labels = {"tier": kw.get("tier", "clang"), "kind": kind, "owner": owner, "severity": severity}
    if "instance" in kw:
        labels["instance"] = kw["instance"]
    return _series("loom_code_tiers_failing", labels, values)


def gauge(name: str, n: int | str, tier: str | None = "clang", **labels: str) -> dict[str, str]:
    values = n if isinstance(n, str) else _steady(n)
    return _series(name, {**({"tier": tier} if tier else {}), **labels}, values)


def tier(entries: int, orgs: int, failing_orgs: int | str, tier_name: str = "clang") -> list[Any]:
    return [
        gauge("loom_code_tier_entries", entries, tier_name),
        gauge("loom_code_tier_orgs", orgs, tier_name),
        gauge("loom_code_tiers_failing_orgs", failing_orgs, tier_name),
    ]


def lags(entries: int, behind: int, measured: int, unmeasured: int, orgs: int) -> list[Any]:
    return [
        gauge("loom_code_tier_entries", entries, "ingest"),
        gauge("loom_code_tier_orgs", 400, "ingest"),
        gauge("loom_code_tiers_behind", behind, "ingest"),
        gauge("loom_code_tiers_measured", measured, "ingest"),
        gauge("loom_code_tiers_unmeasured", unmeasured, "ingest"),
        gauge("loom_code_tiers_behind_orgs", min(behind, orgs), "ingest"),
        gauge("loom_code_tiers_unmeasured_orgs", min(unmeasured, orgs), "ingest"),
    ]


ALERTS = (
    "LoomCodeTiersFailing",
    "LoomCodeTiersFailingRose",
    "LoomCodeTiersFailingFarBehind",
    "LoomCodeTiersBehind",
    "LoomCodeTierLagsUnmeasured",
    "LoomMemoryCodeLinksBehindRose",
)

# (name, series, {alert: (tier or "", the count its summary carries)}); every other
# alert must stay quiet.
CASES: list[tuple[str, list[Any], dict[str, tuple[str, int]]]] = [
    (
        "50 of 60 clang entries failing operator-side across 10 orgs",
        [
            failing(50, "disk", "operator"),
            *tier(60, 10, 10),
            gauge("loom_code_tier_entries", 5000, "ingest"),
        ],
        {"LoomCodeTiersFailing": ("clang", 50)},
    ),
    (
        "two replicas exporting the same count read as that count",
        [
            failing(50, "disk", "operator"),
            failing(50, "disk", "operator", instance="web-2"),
            *tier(60, 10, 10),
            gauge("loom_code_tier_entries", 60, instance="web-2"),
        ],
        {"LoomCodeTiersFailing": ("clang", 50)},
    ),
    (
        "3 first failures among 5,000 healthy entries",
        [failing(3, "network", "shared"), *tier(5000, 400, 3)],
        {},
    ),
    (
        "50 tenant-owned failures",
        [failing(50, "cmake", "tenant"), *tier(60, 10, 0)],
        {},
    ),
    (
        "300 network failures in one org of 400",
        [failing(_step(0, 300), "network", "shared"), *tier(5000, 400, _step(0, 1))],
        {},
    ),
    (
        "the same 300 across 40 orgs",
        [failing(_step(0, 300), "network", "shared"), *tier(5000, 400, _step(0, 40))],
        {"LoomCodeTiersFailing": ("clang", 300), "LoomCodeTiersFailingRose": ("clang", 300)},
    ),
    (
        "a one-org deployment with 10 of 50 entries failing operator-side",
        [failing(10, "egress", "operator"), *tier(50, 1, 1)],
        {"LoomCodeTiersFailing": ("clang", 10)},
    ),
    (
        "a rise of one in a 5,000-entry tier",
        [failing(_step(120, 121), "timeout", "shared"), *tier(5000, 400, 5)],
        {},
    ),
    (
        "a rise from 20 to 130 across 5 orgs",
        [failing(_step(20, 130), "timeout", "shared"), *tier(5000, 400, 5)],
        {"LoomCodeTiersFailingRose": ("clang", 110)},
    ),
    (
        "a rise from a tier that exported only zeros",
        [
            failing(_step(0, 130), "harness", "shared"),
            failing(0, "disk", "operator"),
            *tier(5000, 400, _step(0, 5)),
        ],
        {"LoomCodeTiersFailingRose": ("clang", 130)},
    ),
    (
        "one entry far behind",
        [failing(1, "disk", "operator", "error"), *tier(5000, 400, 1)],
        {},
    ),
    (
        "100 entries far behind across 5 orgs",
        [failing(100, "disk", "operator", "error"), *tier(5000, 400, 5)],
        {"LoomCodeTiersFailingFarBehind": ("clang", 100)},
    ),
    (
        "400 of 5,000 measured entries behind",
        lags(5000, 400, 5000, 0, 40),
        {"LoomCodeTiersBehind": ("ingest", 400)},
    ),
    ("3 entries behind", lags(5000, 3, 5000, 0, 3), {}),
    (
        "400 of 5,000 entries with no known lag",
        lags(5000, 0, 4600, 400, 40),
        {"LoomCodeTierLagsUnmeasured": ("ingest", 400)},
    ),
    (
        "no entry measured",
        lags(5000, 0, 0, 5000, 400),
        {"LoomCodeTierLagsUnmeasured": ("ingest", 5000)},
    ),
    ("3 entries with no known lag", lags(5000, 0, 4997, 3, 3), {}),
    (
        "memory links of 120 of 5,000 repositories newly behind",
        [
            gauge("loom_memory_code_link_repos_behind", _step(0, 120), None),
            gauge("loom_memory_code_link_repos", 5000, None),
        ],
        {"LoomMemoryCodeLinksBehindRose": ("", 120)},
    ),
    (
        "memory links of one repository newly behind",
        [
            gauge("loom_memory_code_link_repos_behind", _step(0, 1), None),
            gauge("loom_memory_code_link_repos", 5000, None),
        ],
        {},
    ),
]


def rules() -> dict[str, Any]:
    docs = render("--set", "alerts.prometheusRule.enabled=true")
    (doc,) = [
        d
        for d in docs
        if d.get("kind") == "PrometheusRule" and d["metadata"]["name"] == "loom-code-tiers"
    ]
    (group,) = [g for g in doc["spec"]["groups"] if g["name"] == GROUP]
    return {"groups": [group]}


def _expected(rule: dict[str, Any], tier_name: str, value: int) -> dict[str, Any]:
    def fill(text: str) -> str:
        text = text.replace("{{ $value }}", str(value))
        return text.replace("{{ $labels.tier }}", tier_name)

    labels = {"severity": rule["labels"]["severity"], **({"tier": tier_name} if tier_name else {})}
    annotations = {k: fill(v) for k, v in rule["annotations"].items()}
    return {"exp_labels": labels, "exp_annotations": annotations}


def rule_tests(path: str, group: dict[str, Any]) -> dict[str, Any]:
    by_name = {r["alert"]: r for r in group["groups"][0]["rules"]}
    tests = []
    for name, series, fires in CASES:
        checks = []
        for alert in ALERTS:
            hit = fires.get(alert)
            exp = [_expected(by_name[alert], *hit)] if hit else []
            checks.append({"eval_time": EVAL, "alertname": alert, "exp_alerts": exp})
        tests.append(
            {"name": name, "interval": "1m", "input_series": series, "alert_rule_test": checks}
        )
    return {"rule_files": [path], "evaluation_interval": "1m", "tests": tests}


def main() -> int:
    group = rules()
    for r in group["groups"][0]["rules"]:
        # the rule names only series the gauges export
        names = set(re.findall(r"\bloom_[a-z_]+\b", r["expr"]))
        assert names <= EXPORTED, f"{r['alert']} reads {names - EXPORTED}"
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "rules.yaml").write_text(yaml.safe_dump(group), encoding="utf-8")
        tests = rule_tests("rules.yaml", group)
        Path(tmp, "tests.yaml").write_text(yaml.safe_dump(tests), encoding="utf-8")
        run = subprocess.run(
            ["promtool", "test", "rules", "tests.yaml"],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=120,
        )
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    return run.returncode


# What the code-tier gauges export under OTLP-to-Prometheus names (annotation units add
# no suffix); tests/unit/test_code_tier_metrics.py holds this list to the instruments.
EXPORTED = {
    "loom_code_tiers_failing",
    "loom_code_tier_entries",
    "loom_code_tier_orgs",
    "loom_code_tiers_failing_orgs",
    "loom_code_tiers_behind",
    "loom_code_tiers_measured",
    "loom_code_tiers_unmeasured",
    "loom_code_tiers_behind_orgs",
    "loom_code_tiers_unmeasured_orgs",
    "loom_memory_code_link_repos_behind",
    "loom_memory_code_link_repos",
}


if __name__ == "__main__":
    raise SystemExit(main())
