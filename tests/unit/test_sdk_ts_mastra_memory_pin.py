"""Install commands name the @mastra/memory version the TypeScript SDK tests against."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGES = ("sdk/typescript/README.md", "docs/features/integrations/frameworks.md")


def test_every_install_command_names_the_tested_mastra_memory() -> None:
    package = json.loads((ROOT / "sdk/typescript/package.json").read_text())
    tested = package["devDependencies"]["@mastra/memory"]
    for page in PAGES:
        named = re.findall(r"@mastra/memory@([0-9][^\s`]*)", (ROOT / page).read_text())
        assert named, f"{page} names no @mastra/memory version"
        assert set(named) == {tested}, f"{page} names {sorted(set(named))}; CI tests {tested}"
