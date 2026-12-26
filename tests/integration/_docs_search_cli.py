"""`loom docs search` run as the CLI a person runs: a subprocess of this Python, with the
repository's SDK on its path, against a running server under a caller's token."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def docs_search(
    base: str, token: str, org: str, namespace: str, *argv: str
) -> subprocess.CompletedProcess[str]:
    """`loom docs search <argv>` in `org`'s `namespace` at the server at `base`."""
    env = {
        **os.environ,
        "LOOM_API_KEY": token,
        "LOOM_BASE_URL": base,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }
    command = [sys.executable, "-m", "loom", "docs", "search", *argv]
    command += ["--org", org, "--namespace", namespace]
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=300, cwd=ROOT)
