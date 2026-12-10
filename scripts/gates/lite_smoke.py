"""Loom Lite from an installed `clickhouse-loom-lite`, as an application starts it: the
Python SDK's `loom.lite.start` runs it on a fresh data directory, then a memory is
written and found, a Word file is ingested through the bundled extractor, the
dashboard is served, and the supervisor stops cleanly on SIGTERM.

    uv run --no-project --with ./sdk/python python scripts/gates/lite_smoke.py <data dir>

`clickhouse-loom-lite` must be on PATH; the shell's LOOM_* settings reach it.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path

from loom import Agent, lite

DOCUMENT = Path(__file__).resolve().parents[2] / "bench/docparse/corpus/office_0.docx"
# The org of Lite's one user (settings.self_signup_org), which an upload names itself.
ORG = os.environ.get("LOOM_SELF_SIGNUP_ORG", "dev")


async def exercise(url: str) -> None:
    async with Agent(org=ORG, namespace="lite-smoke", agent="smoke", base_url=url) as agent:
        await agent.memory.set("deploy_window", "Deploys run on Tuesday and Thursday only.")
        hits = await agent.memory.search("which days do deploys run")
        assert [h.memory_key for h in hits][:1] == ["deploy_window"], hits
        status = await agent.knowledge.ingest_file(DOCUMENT, timeout_s=300)
        assert status["state"] == "ready", status


def main(data: Path) -> None:
    started = time.monotonic()
    url = lite.start(data, port=int(os.environ.get("LITE_SMOKE_PORT", "7777")))
    print(f"Loom Lite served {data} at {url} after {time.monotonic() - started:.0f} s")
    asyncio.run(exercise(url))
    with urllib.request.urlopen(f"{url}/", timeout=10) as page:
        assert page.status == 200 and b'<div id="root"' in page.read()
    running = data / lite.RUNNING_FILE
    pid = json.loads(running.read_text())["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 60
    while running.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not running.exists(), "Loom Lite did not stop within 60 s of SIGTERM"
    print("Loom Lite: memory written and found, a document ingested, the dashboard served")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
