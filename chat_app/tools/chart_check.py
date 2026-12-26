"""Lint, render and validate the chat app chart, and check its refusals.

Each example lints under `helm lint --strict` and renders to manifests kubeconform
accepts: the embedded one as one replica on a claim, replaced by `Recreate`, with no
disruption budget and its welcome file mounted beside the config; the Postgres one as
two replicas under a budget of one; the delegation one as the Postgres one with the
consent callback's port, a Service and an Ingress for it, and one NetworkPolicy ingress
rule. The other two take no inbound traffic. Each refused value is refused with the
values schema and, with it skipped, by the templates, which name why.

    python3 -IBu chat_app/tools/chart_check.py

Needs `helm` and `kubeconform` on PATH, and nothing outside the standard library.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

CHART = Path(__file__).resolve().parents[1] / "chart"
EMBEDDED = CHART / "examples" / "embedded-values.yaml"
POSTGRES = CHART / "examples" / "postgres-values.yaml"
DELEGATION = CHART / "examples" / "delegation-values.yaml"
KUBERNETES = "1.30.0"
# (values file, --set arguments, what the templates say)
REFUSALS = (
    (EMBEDDED, ("replicas=2",), "the embedded store serves one replica"),
    (
        EMBEDDED,
        ("network.httpsCidrs=null", "network.httpsPods=null"),
        "needs at least one HTTPS egress",
    ),
    (
        POSTGRES,
        ("network.store.cidrs=null", "network.store.pods=null"),
        "postgres mode needs a store egress",
    ),
    (POSTGRES, ("secrets.loomKey.name=chat-app-key",), "exactly one of secrets.loomKey.name"),
    (EMBEDDED, ("alerts.prometheusRule.enabled=true",), "alerts need telemetry.otlpEndpoint"),
    (
        EMBEDDED,
        ("config.telemetry.service_name=chat",),
        "config.telemetry.service_name is set by the chart",
    ),
    (EMBEDDED, ("image=registry.example/loom/chat-app:1.0",), "must be an @sha256: reference"),
    (EMBEDDED, ("network.dns.nameservers=null",), "needs at least one DNS nameserver"),
    (DELEGATION, ("delegation.ingressFrom=null",), "delegation needs delegation.ingressFrom"),
    (DELEGATION, ("secrets.stateKey.name=",), "delegation needs secrets.stateKey.name"),
    (
        DELEGATION,
        ("secrets.loomKey.name=", "secrets.loomToken.name=chat-app-token"),
        "delegation needs secrets.loomKey.name",
    ),
    (
        EMBEDDED,
        ("config.delegation.enabled=true",),
        "config.delegation.enabled is set by the chart",
    ),
    (
        POSTGRES,
        ("config.ui.home_markdown_file=/etc/loom-chat-app/home.md",),
        "config.ui.home_markdown_file is set by the chart",
    ),
)


def run(*cmd: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=120)


def render(values: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run("helm", "template", "loom-chat-app", str(CHART), "-f", str(values), *args)


def documents(rendered: str) -> list[str]:
    return [doc for doc in rendered.split("\n---\n") if "\nkind: " in "\n" + doc]


def kinds(rendered: str, kind: str) -> list[str]:
    return [doc for doc in documents(rendered) if f"\nkind: {kind}\n" in "\n" + doc + "\n"]


def rendered_problems(values: Path, expected: dict[str, str | int | bool]) -> list[str]:
    problems = []
    done = run("helm", "lint", "--strict", str(CHART), "-f", str(values))
    if done.returncode != 0:
        return [f"{values.name}: helm lint: {done.stdout}{done.stderr}"]
    done = render(values)
    if done.returncode != 0:
        return [f"{values.name}: helm template: {done.stderr}"]
    out = done.stdout
    [workload] = kinds(out, "Deployment")
    for line in (f"  replicas: {expected['replicas']}", f"    type: {expected['strategy']}"):
        if f"\n{line}\n" not in workload:
            problems.append(f"{values.name}: no {line.strip()!r} in the Deployment")
    budgets = kinds(out, "PodDisruptionBudget")
    if len(budgets) != expected["budgets"]:
        problems.append(f"{values.name}: {len(budgets)} PodDisruptionBudgets")
    if any("\n  maxUnavailable: 1\n" not in budget for budget in budgets):
        problems.append(f"{values.name}: a PodDisruptionBudget without maxUnavailable: 1")
    claims = kinds(out, "PersistentVolumeClaim")
    if len(claims) != expected["claims"]:
        problems.append(f"{values.name}: {len(claims)} PersistentVolumeClaims")
    # The consent callback is the one inbound port, and only under delegation.
    inbound = (
        len(kinds(out, "Service")),
        len(kinds(out, "Ingress")),
        "\n            - name: callback\n" in workload,
        all("\n  ingress:\n" in policy for policy in kinds(out, "NetworkPolicy")),
    )
    if inbound != (expected["inbound"],) * 2 + (bool(expected["inbound"]),) * 2:
        problems.append(f"{values.name}: Services, Ingresses, port, ingress rule: {inbound}")
    # The welcome file is mounted only when the values hold one.
    home = "\n              - {key: home.md, path: home.md}\n" in workload
    if home != expected["home"] or home != ("\n  home.md: " in out):
        problems.append(f"{values.name}: the welcome file mounted: {home}")
    schema = run("kubeconform", "-strict", "-summary", "-kubernetes-version", KUBERNETES, stdin=out)
    if schema.returncode != 0:
        problems.append(f"{values.name}: kubeconform: {schema.stdout}{schema.stderr}")
    return problems


def refusal_problems(values: Path, sets: tuple[str, ...], said: str) -> list[str]:
    args = [arg for value in sets for arg in ("--set", value)]
    case = f"{values.name} {' '.join(sets)}"
    problems = []
    if render(values, *args).returncode == 0:
        problems.append(f"accepted: {case}")
    done = render(values, "--skip-schema-validation", *args)
    if done.returncode == 0:
        problems.append(f"accepted without the schema: {case}")
    elif said not in done.stderr:
        problems.append(f"refused without saying {said!r}: {case}: {done.stderr}")
    return problems


def main() -> int:
    problems = rendered_problems(
        EMBEDDED,
        {
            "replicas": 1,
            "strategy": "Recreate",
            "budgets": 0,
            "claims": 1,
            "inbound": 0,
            "home": True,
        },
    )
    problems += rendered_problems(
        POSTGRES,
        {
            "replicas": 2,
            "strategy": "RollingUpdate",
            "budgets": 1,
            "claims": 0,
            "inbound": 0,
            "home": False,
        },
    )
    problems += rendered_problems(
        DELEGATION,
        {
            "replicas": 2,
            "strategy": "RollingUpdate",
            "budgets": 1,
            "claims": 0,
            "inbound": 1,
            "home": False,
        },
    )
    for values, sets, said in REFUSALS:
        problems += refusal_problems(values, sets, said)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
