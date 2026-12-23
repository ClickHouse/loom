"""Render the chat app chart's alert rules and run them under promtool.

The chart renders as release `loom-chat-app` from the Postgres example with the rules on,
so its job is `loom/loom-chat-app`: the job every series and expected label in
chat_app/chart/rules/tests/*.test.yaml carries. `promtool check rules` reads the rendered
groups, then `promtool test rules` runs each test file against them.

    python3 -IBu chat_app/tools/rules_promtool.py

Needs `helm` and `promtool` on PATH, and nothing outside the standard library: the
PrometheusRule's `spec` is a rule file's top level, so the groups are its lines, unindented.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHART = Path(__file__).resolve().parents[1] / "chart"
TESTS = CHART / "rules" / "tests"
# What each test file's rule_files names.
RENDERED = "alerts.rules.yaml"
RENDER = (
    *("-f", str(CHART / "examples" / "postgres-values.yaml")),
    *("--set", "alerts.prometheusRule.enabled=true"),
    *("--set", "telemetry.otlpEndpoint=http://collector:4318"),
    *("--show-only", "templates/prometheusrule.yaml"),
)


def rule_file(rendered: str) -> str:
    """The rule file of a rendered PrometheusRule: its `spec`, one level out."""
    _, found, spec = rendered.partition("\nspec:\n")
    if not found:
        raise SystemExit("helm template: no PrometheusRule spec")
    lines = spec.splitlines()
    if any(line and not line.startswith("  ") for line in lines):
        raise SystemExit("helm template: the PrometheusRule holds more than its spec")
    return "".join(line[2:] + "\n" for line in lines)


def rendered_rules() -> str:
    cmd = ["helm", "template", "loom-chat-app", str(CHART), *RENDER]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise SystemExit(f"helm template: {done.stderr}")
    return rule_file(done.stdout)


def promtool(*args: str, cwd: str) -> int:
    run = subprocess.run(["promtool", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    return run.returncode


def main() -> int:
    tests = sorted(TESTS.glob("*.test.yaml"))
    if not tests:
        raise SystemExit(f"no promtool tests under {TESTS}")
    rules = rendered_rules()
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, RENDERED).write_text(rules, encoding="utf-8")
        for test in tests:
            shutil.copy(test, tmp)
        failed = promtool("check", "rules", RENDERED, cwd=tmp)
        failed |= promtool("test", "rules", *(t.name for t in tests), cwd=tmp)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
