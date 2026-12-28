"""The chart's lint, renders and refusals (chat_app/tools/chart_check.py), when helm and
kubeconform are on PATH; the chart config the image smoke checks is the chart's shape."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from loom_chat_app import inventory
from loom_chat_app.config import ChatAppConfig

APP = Path(__file__).resolve().parents[1]
CHART = APP / "chart"


def test_the_chart_lints_renders_and_refuses() -> None:
    if not (shutil.which("helm") and shutil.which("kubeconform")):
        pytest.skip("needs helm and kubeconform; the chat app workflow's chart job runs them")
    tool = APP / "tools" / "chart_check.py"
    done = subprocess.run(
        [sys.executable, "-IBu", str(tool)], capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr


def test_the_chart_renders_the_config_the_app_loads(tmp_path: Path) -> None:
    if not shutil.which("helm"):
        pytest.skip("needs helm; the chat app workflow's chart job runs it")
    for values in sorted((CHART / "examples").glob("*-values.yaml")):
        done = subprocess.run(
            ["helm", "template", "loom-chat-app", str(CHART), "-f", str(values)]
            + ["--show-only", "templates/configmap.yaml"],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        data = yaml.safe_load(done.stdout)["data"]
        rendered = yaml.safe_load(data["config.yaml"])
        # The chart's mounts, moved under tmp_path so the files the config names exist.
        text = yaml.safe_dump(rendered).replace("/run/secrets/loom-chat-app", str(tmp_path))
        text = text.replace("/etc/loom-chat-app", str(tmp_path))
        for name in ("loom-key.pem", "loom-token", "store-dsn", "platform-bot_token"):
            (tmp_path / name).write_text("x")
        (tmp_path / "platform-app_token").write_text("x")
        (tmp_path / "delegation-state-key").write_text("x")
        if "home.md" in data:
            (tmp_path / "home.md").write_text(data["home.md"], encoding="utf-8")
        cfg = ChatAppConfig.model_validate(yaml.safe_load(text))
        assert str(cfg.readiness.status_file) == "/run/chat-app/ready.json"
        assert cfg.telemetry.service_name == "loom-chat-app"
        # The welcome file is the chart's mount of `homeMarkdown`; without one the ui
        # section is the values' own, so a build that knows no welcome file loads it too.
        given = yaml.safe_load(values.read_text())
        home = given.get("homeMarkdown", "")
        assert cfg.ui.welcome_text == (home.strip() or inventory.text("welcome_default", {}))
        if not home:
            assert rendered.get("ui") == given["config"].get("ui")
        # The rest of the telemetry section is the values' own.
        telemetry = given["config"].get("telemetry", {})
        assert cfg.telemetry.export_interval_s == telemetry.get("export_interval_s", 60)
        # The delegation switch and its key file are the chart's. Off, the section is the
        # values' own, so a build without delegation loads the config too.
        enabled = given.get("delegation", {}).get("enabled", False)
        assert cfg.delegation.enabled == enabled
        assert (cfg.delegation.state_key_file is not None) == enabled
        if not enabled:
            assert rendered.get("delegation") == given["config"].get("delegation")


def test_the_smoke_config_loads_with_its_secret_files(tmp_path: Path) -> None:
    text = (CHART / "examples" / "config.yaml").read_text(encoding="utf-8")
    for name in ("loom-token", "platform-app_token", "platform-bot_token"):
        (tmp_path / name).write_text("x")
    cfg = ChatAppConfig.model_validate(
        yaml.safe_load(text.replace("/run/secrets/loom-chat-app", str(tmp_path)))
    )
    assert cfg.platform.adapter == "slack" and cfg.loom.token_file == tmp_path / "loom-token"
    assert "limits" not in yaml.safe_load(text)  # the smoke adds a refused one
