#!/usr/bin/env python3
"""Print the effective repository-job settings as LOOM_* assignments.

The JVM harness clears its build environment down to an allowlist, so a
sandbox requirement set through LOOM_SETTINGS_FILE (or LOOM_ENV_FILE) would
otherwise be lost: the helper would read the cleared environment's default
and start a plain child on a host without a sandbox. Resolve the values here,
in the full environment, and pass the resolved values to the helper.

    jvm_settings.py  ->  LOOM_CODE_SANDBOX_REQUIRED=true
                          LOOM_CODE_SANDBOX_CPU_SECONDS=7200
                          ...
"""

from __future__ import annotations

import sys
from pathlib import Path

# The harness may run from a checkout; the server package is at the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_FIELDS = (
    ("LOOM_CODE_SANDBOX_REQUIRED", "code_sandbox_required"),
    ("LOOM_CODE_SANDBOX_CPU_SECONDS", "code_sandbox_cpu_seconds"),
    ("LOOM_CODE_SANDBOX_MEMORY_MB", "code_sandbox_memory_mb"),
    ("LOOM_CODE_SANDBOX_MAX_PIDS", "code_sandbox_max_pids"),
    ("LOOM_CODE_SANDBOX_MAX_FILE_MB", "code_sandbox_max_file_mb"),
)


def main() -> int:
    from server.settings import settings

    for env_name, field in _FIELDS:
        value = getattr(settings, field)
        # Lowercase keeps pydantic's bool parser happy ("True"/"False" are
        # accepted, but "true"/"false" are unambiguous).
        print(f"{env_name}={str(value).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
