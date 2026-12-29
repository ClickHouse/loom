"""Whether the Pillow release Loom Lite pins is on PyPI. Lite installs from wheels alone,
and the server lock builds its Pillow from source, so until that release is published no
install of Lite can resolve: this says so once instead of each install failing on its own.

    python3 scripts/gates/lite_pillow.py            # a warning, exit 0, a PyPI outage too
    python3 scripts/gates/lite_pillow.py --release  # a warning, exit 0; a PyPI outage exits 1
    python3 scripts/gates/lite_pillow.py --final    # missing release or PyPI outage exits 1

In a GitHub Actions step it also sets the step output `published`: true, false, or
unknown when PyPI did not answer. A release fails on unknown, since what waits on Lite
would be held with the run green; re-running its failed jobs asks again.
Standard library only: it runs before any environment is installed.
"""

from __future__ import annotations

import os
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

LITE_PYPROJECT = Path(__file__).resolve().parents[2] / "lite" / "pyproject.toml"
PREFIX = "pillow=="


def pinned() -> str:
    """The Pillow release Lite pins outside the server lockfile."""
    config = tomllib.loads(LITE_PYPROJECT.read_text())["tool"]["hatch"]["metadata"]["hooks"]
    matches: list[str] = [r for r in config["custom"]["requires"] if r.startswith(PREFIX)]
    if len(matches) != 1:
        raise SystemExit(f"{LITE_PYPROJECT}: expected one {PREFIX}<version> requirement")
    return matches[0].removeprefix(PREFIX)


def published(version: str) -> bool:
    """Whether PyPI has the release. An answer other than 200 or 404 raises."""
    url = f"https://pypi.org/pypi/pillow/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=30):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def _output(state: str) -> None:
    """The step output `published` (`true`, `false`, or `unknown` when PyPI did not
    answer), in a GitHub Actions step."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as f:
            f.write(f"published={state}\n")


def main(argv: list[str]) -> int:
    final = "--final" in argv
    release = final or "--release" in argv
    version = pinned()
    try:
        found = published(version)
    except OSError as e:
        _output("unknown")
        level = "error" if release else "warning"
        print(f"::{level} title=PyPI did not answer::Could not check pillow {version}: {e}")
        return 1 if release else 0
    if not found:
        _output("false")
        level = "error" if final else "warning"
        print(
            f"::{level} title=pillow {version} is not on PyPI::Loom Lite pins pillow "
            f"{version} (lite/pyproject.toml). Its smoke test and publication wait for "
            "that release."
        )
        return 1 if final else 0
    _output("true")
    print(f"pillow {version}, which Lite pins, is on PyPI")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
