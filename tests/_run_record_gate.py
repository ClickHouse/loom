"""The run record's gate as each test starts it, for the unit and integration suites,
which import the fixture into their conftests.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _run_reads_gate_never_opened() -> Iterator[None]:
    """No process of the deployment has found the run record's gate open: its key reads
    absent and takes no write, with no statement, and no test carries this process's answer
    to the next. A key that a server, or a lifespan run in this process, stored on an
    integration test's stores would otherwise make a test that sends no heartbeat refuse a
    bot 503 `fleet_unread`. The gate still opens on a live replica at the migration, such
    as CI's server. A test of the gate replaces `gate_opened` and `note_gate_opened` in
    `server.memory.store.run_reads`. (Not the `monkeypatch` fixture: an autouse fixture
    that takes it makes every test's monkeypatch outlive the unit suite's process-state
    check.)"""
    from server.memory.app import run_reads
    from server.memory.store import run_reads as store

    async def absent() -> bool:
        return False

    async def no_write() -> None:
        return None

    # Before too: a module-scoped fixture may have asked the gate before this one ran.
    run_reads._reset_for_tests()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "gate_opened", absent)
        patch.setattr(store, "note_gate_opened", no_write)
        yield
    run_reads._reset_for_tests()
