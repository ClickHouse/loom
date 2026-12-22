"""Whether the chdb-core and Pillow releases Loom Lite pins are on PyPI. Lite
installs from PyPI alone, so until both releases are published no install of Lite can
resolve, and this says so once instead of each install failing on its own.

    python3 scripts/gates/lite_engine.py            # source integration requires only chdb-core
    python3 scripts/gates/lite_engine.py --report   # a warning, exit 0, a PyPI outage too
    python3 scripts/gates/lite_engine.py --release  # a warning, exit 0; a PyPI outage exits 1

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


def pinned(pyproject: Path = LITE_PYPROJECT) -> dict[str, str]:
    """The PyPI releases Lite pins outside the server lockfile."""
    config = tomllib.loads(pyproject.read_text())["tool"]["hatch"]["metadata"]["hooks"]
    pins = {}
    for name in ("chdb-core", "pillow"):
        prefix = f"{name}=="
        matches = [r for r in config["custom"]["requires"] if r.startswith(prefix)]
        if len(matches) != 1:
            raise SystemExit(f"{pyproject}: expected one {prefix}<version> requirement")
        pins[name] = matches[0].removeprefix(prefix)
    return pins


def published(package: str, version: str) -> bool:
    """Whether PyPI has the release. An answer other than 200 or 404 raises."""
    url = f"https://pypi.org/pypi/{package}/{version}/json"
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
    release = "--release" in argv
    report = release or "--report" in argv
    for name, version in pinned().items():
        # Manual integration runs from source with the engine and no local embedder.
        required_for_source = not report and name == "chdb-core"
        try:
            found = published(name, version)
        except OSError as e:
            if required_for_source:
                raise
            _output("unknown")
            level = "error" if release else "warning"
            print(f"::{level} title=PyPI did not answer::Could not check {name} {version}: {e}")
            return 1 if release else 0
        if not found:
            _output("false")
            level = "error" if required_for_source else "warning"
            print(
                f"::{level} title={name} {version} is not on PyPI::Loom Lite pins {name} "
                f"{version} (lite/pyproject.toml). Its smoke test and publication wait "
                "for that release."
            )
            return 1 if required_for_source else 0
    _output("true")
    print("The chdb-core and Pillow releases Lite pins are on PyPI")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
