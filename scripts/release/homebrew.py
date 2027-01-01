"""Pin the tap to a published Lite wheel from PyPI's version-specific JSON response."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

FORMULA = Path(__file__).resolve().parents[2] / "Formula/clickhouse-loom-lite.rb"
FILES = r"https://files\.pythonhosted\.org/packages/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{60}/"
PIN = re.compile(
    rf'^  url "{FILES}clickhouse_loom_lite-(\d+\.\d+\.\d+)-py3-none-any\.whl", using: :nounzip\n'
    r'  sha256 "[a-f0-9]{64}"$',
    re.MULTILINE,
)


def update(formula: str, version: str, files: list[dict[str, Any]]) -> str:
    """An older release or a retry of the pinned release leaves the formula alone."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("the formula takes a final release")
    (pin,) = PIN.finditer(formula)
    if tuple(map(int, version.split("."))) <= tuple(map(int, pin[1].split("."))):
        return formula
    name = f"clickhouse_loom_lite-{version}-py3-none-any.whl"
    (wheel,) = (item for item in files if item["filename"] == name and not item["yanked"])
    url, digest = wheel["url"], wheel["digests"]["sha256"]
    if not re.fullmatch(FILES + re.escape(name), url) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError(f"invalid URL or checksum for {name}")
    return PIN.sub(f'  url "{url}", using: :nounzip\n  sha256 "{digest}"', formula)


if __name__ == "__main__":
    FORMULA.write_text(update(FORMULA.read_text(), sys.argv[1], json.load(sys.stdin)["urls"]))
