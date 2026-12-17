"""The control of a repository's store, behind one contract.

`CodeStoreControl` (`contract.py`) is the only way a caller touches the `code_store/` and
`code_store_reads/` keys of loom.control_state, loom.code_store_intents and the store's
membership, switch and fence state. `code_store_control` hands out the implementation: the
Keeper one (`keeper/`), which holds each repository's whole control state as one KeeperMap
key and changes it by compare-and-set, the way `server/core/leases.py` takes a lease.
ClickHouse-only and Lite (chDB, which embeds a Keeper) run the same code; there is no second
implementation to choose.
`tests/unit/test_store_control_contract.py` holds the implementation to the promises of the
contract and `tests/unit/test_store_control_guard.py` keeps the callers on the contract.
"""

from __future__ import annotations

from typing import Any

from server.code.app.index.store_control.contract import CodeStoreControl, StoreRow

__all__ = [
    "CodeStoreControl",
    "StoreRow",
    "code_store_control",
    "load_earlier_registry",
    "reset_for_tests",
]


def code_store_control(repo: Any | None = None, *, ch: Any | None = None) -> CodeStoreControl:
    """The store control, working through `repo` (a `CodeRepo`; the default is one over
    `ch`)."""
    from server.code.app.index.store_control.keeper.control import KeeperStoreControl

    return KeeperStoreControl(repo, ch=ch)


async def load_earlier_registry(ch: Any | None = None) -> int:
    """Give the repositories an earlier build kept in loom.code_stores their keys (the ones
    that have none); the number made. Idempotent, run at every boot until a later migration
    drops the table."""
    from server.code.app.index.store_control.keeper import legacy
    from server.code.store.index import CodeRepo

    return await legacy.load_earlier_registry(CodeRepo(ch))


def reset_for_tests() -> None:
    """Forget what this process reported and read."""
    from server.code.app.index.store_control.keeper import snapshot

    snapshot.reset_for_tests()
