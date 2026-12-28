"""Whether this process applies branch inheritance (server/code/domain/inheritance.py): only
once every live process runs the migration that added it (`machines.fleet_at`), since a
build without it reads no branch through its trunk. The code-repos refresher asks the fleet
at each registry read (`repo_registry.start_refresher`); the gate reads the answer with no
I/O. A fleet that cannot be read, and a rollback to a build without the migration, turn it
off again: narrower."""

from __future__ import annotations

from typing import Any

from server.auth import machines
from server.code.domain.inheritance import INHERITANCE_MIGRATION
from server.core.ch import get_client

_applied = False


def applied() -> bool:
    """Whether readers take a branch's trunk readers. No I/O."""
    return _applied


async def refresh_fleet(ch: Any | None = None) -> None:
    """Ask the fleet again. Never raises: an unread fleet answers False."""
    global _applied
    _applied = await machines.fleet_at(ch or get_client(), INHERITANCE_MIGRATION)
