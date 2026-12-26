"""The run record's gate key (`server.memory.store.run_reads.GATE_KEY`) as the run reads
tests hold it: held, absent, or one that cannot be read or created."""

from __future__ import annotations

import pytest

from server.memory.app import run_reads


class GateKey:
    """The deployment's record that the gate opened: held, absent, or one that cannot be
    read or created (None). Counts the reads and the creates."""

    def __init__(self) -> None:
        self.held: bool | None = False
        self.reads = self.creates = 0

    async def read(self) -> bool:
        self.reads += 1
        if self.held is None:
            raise run_reads.RunReadsUnavailable("ConnectionError")
        return self.held

    async def create(self) -> None:
        self.creates += 1
        if self.held is None:
            raise run_reads.RunReadsUnavailable("ConnectionError")
        self.held = True


def install_gate_key(monkeypatch: pytest.MonkeyPatch) -> GateKey:
    """A process that has not seen the gate open, in a deployment none has: the store's
    reads and creates of the key go to the `GateKey` returned."""
    key = GateKey()
    monkeypatch.setattr(run_reads.store, "gate_opened", key.read)
    monkeypatch.setattr(run_reads.store, "note_gate_opened", key.create)
    run_reads._reset_for_tests()
    return key
