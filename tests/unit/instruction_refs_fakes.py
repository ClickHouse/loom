"""The refs store the instruction hide reads, for a test that runs a serving path through
its real handler and compares the work the request counts.

`CountedRefs.refs` holds every ref in the org, in any namespace. Each read of the store
(the repository's refs under the names it binds, and whether the org holds any) notes one
statement of 100 bytes for each ref it selects on the request's work bag, as the ClickHouse
client notes a statement's summary. Each return from `instruction_hide.present_refs` notes
one more statement of no rows, so a private block left open past the hide hides that
statement too. A module that imports `present_refs` by name (`memory.for_file`) is named
in `imported_by`, so its calls note that statement too.

`refs_on_local` holds refs in the real table on clickhouse-local, for a test that runs the
real refs read.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from server.core import request_work
from server.memory.app import instruction_hide
from server.memory.store.instructions import TABLE, RefRow, RepoRefs
from tests.unit.clickhouse_local import KeptCH, ddl

BOTH = ("claude-code", "codex")


def ref_row(
    namespace: str, key: str, *, sha8: str, agent: str = "a", loaded_by: tuple[str, ...] = BOTH
) -> RefRow:
    """A `present` ref of the memory `key` of `namespace` at hash prefix `sha8`."""
    return RefRow(
        namespace=namespace,
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{key}")),
        agent=agent,
        memory_key=key,
        content_sha8=sha8,
        loaded_by=loaded_by,
    )


def _note(n: int) -> None:
    request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})


class CountedRefs:
    """The refs in the org, the store's reads of them, and the hide's returns (`served`)."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, imported_by: Sequence[ModuleType] = ()
    ) -> None:
        self.refs: list[RefRow] = []
        self.served = 0
        present_refs = instruction_hide.present_refs

        async def _has_refs(org: str, **_: Any) -> bool:
            _note(min(len(self.refs), 1))
            return bool(self.refs)

        async def _refs_for_repo(
            org: str, repo_id: str, names: Sequence[str], **_: Any
        ) -> RepoRefs:
            selected = [ref for ref in self.refs if ref.namespace in names]
            _note(len(selected))
            return RepoRefs({ref.key: ref for ref in selected})

        async def _present_refs(org: str, targets: Any, *, op: str) -> instruction_hide.Stated:
            stated = await present_refs(org, targets, op=op)
            self.served += 1
            _note(0)
            return stated

        monkeypatch.setattr(instruction_hide.store, "org_has_refs", _has_refs)
        monkeypatch.setattr(instruction_hide.store, "refs_for_repo", _refs_for_repo)
        for module in (instruction_hide, *imported_by):
            monkeypatch.setattr(module, "present_refs", _present_refs)

    def hold(self, *refs: RefRow) -> None:
        """The org holds `refs` alone, read afresh: this replica's caches are emptied."""
        self.refs[:] = refs
        self.served = 0
        instruction_hide._PRESENT.clear()
        instruction_hide._ORG.clear()


async def refs_on_local(
    path: Path, org: str, repo_id: str, refs: Sequence[RefRow], *, crowd: str, n: int
) -> KeptCH:
    """loom.memory_instruction_refs on clickhouse-local, kept under `path`, holding `refs`
    of the repository and `n` present refs of it in namespace `crowd`, each of a memory of
    its own."""
    ch = KeptCH(path, ddl("memory_instruction_refs"))
    rows = [
        {**asdict(r), "org": org, "repo_id": repo_id, "loaded_by": list(r.loaded_by)} for r in refs
    ]
    if rows:
        await ch.insert(TABLE, rows)
    await ch.execute(
        f"INSERT INTO {TABLE} (org, repo_id, namespace, memory_id, memory_key, content_sha8, "
        "state, loaded_by, version) SELECT {org:String}, {repo:String}, {ns:String}, "
        "generateUUIDv4(number), concat('k', toString(number)), 'aaaaaaaa', 'present', "
        "['claude-code', 'codex'], 1 FROM numbers({n:UInt32})",
        {"org": org, "repo": repo_id, "ns": crowd, "n": n},
    )
    return ch
