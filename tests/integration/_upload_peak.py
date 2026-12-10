"""Run as a module in a fresh process: store one upload through knowledge.upload's
`_store` and print how far the process's resident high-water mark (VmHWM) rose, as a
multiple of the upload's size. A fresh process, because the high-water mark only ever
rises: in a test process that already peaked higher it would read no growth.

`python -m tests.integration._upload_peak <org> <MiB>`, with the storage in the
environment (a ClickHouse server, or LOOM_STORAGE=chdb with its own LOOM_CHDB_PATH, whose
engine runs in this process). Test code only."""

from __future__ import annotations

import asyncio
import random
import sys
from collections.abc import AsyncIterator

MIB = 1024 * 1024


def high_water() -> int:
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    raise RuntimeError("no VmHWM in /proc/self/status")


class _Upload:
    """A request whose body is one file of random bytes, which do not compress, arriving
    in 1 MiB chunks."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.headers = {"content-length": str(size)}

    async def stream(self) -> AsyncIterator[bytes]:
        for _ in range(self.size // MIB):
            yield random.randbytes(MIB)


async def _measure(org: str, size: int) -> float:
    from server.core.ch import get_client
    from server.core.schema import migrate
    from server.knowledge.app import upload_routes
    from server.settings import settings

    if settings.storage == "chdb" and migrate.main([]) != 0:
        raise RuntimeError("migrations failed")
    await get_client().connect()
    # A small upload first, so the first statement's own allocations are not counted.
    warm = _Upload(MIB)
    await upload_routes._store(warm, org, "n", "warm.txt", "txt", "text/plain", "")  # type: ignore[arg-type]
    before = high_water()
    response = await upload_routes._store(
        _Upload(size),
        org,
        "n",
        "big.txt",
        "txt",
        "text/plain",
        "",  # type: ignore[arg-type]
    )
    assert response.status_code == 201, response.body
    return (high_water() - before) / size


if __name__ == "__main__":
    print(f"{asyncio.run(_measure(sys.argv[1], int(sys.argv[2]) * MIB)):.3f}")
