"""The image runs as an unprivileged user on the source worker's pinned base images, and
its default command reads the chart's config file."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINNED = re.compile(r"\S+@sha256:[0-9a-f]{64}")


def lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def pins(path: Path) -> set[str]:
    return {pin for line in lines(path) if not line.startswith("#") for pin in PINNED.findall(line)}


def instruction(path: Path, name: str) -> list[str]:
    return [line.removeprefix(name + " ") for line in lines(path) if line.startswith(name + " ")]


def test_the_image_runs_as_uid_10001() -> None:
    assert instruction(ROOT / "chat_app" / "Dockerfile", "USER") == ["10001:10001"]


def test_the_base_images_are_the_source_worker_s() -> None:
    ours = pins(ROOT / "chat_app" / "Dockerfile")
    assert len(ours) == 2
    assert ours == pins(ROOT / "source_worker" / "Dockerfile")


def test_the_default_command_serves_the_chart_s_config() -> None:
    [cmd] = instruction(ROOT / "chat_app" / "Dockerfile", "CMD")
    argv = json.loads(cmd)
    assert argv == ["--config", "/etc/loom-chat-app/config.yaml", "serve"]
    [entrypoint] = instruction(ROOT / "chat_app" / "Dockerfile", "ENTRYPOINT")
    assert json.loads(entrypoint) == ["python", "-IBu", "-m", "loom_chat_app.cli"]
