"""A kept decision's writes: its records rewritten once from storage, each change built
from the version read, and its people tags cleared over the live heads it read. The
stores are fakes; the statements are checked by their own tests.

A defect these fail on: a record rewritten from a stale copy, a kept record left holding
the person's keys or written outside the erasure form that drops its lower versions, a
record moved since the read reported as done, and a tag clear lost to a head written
since its read.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import speaker_decisions as sd
from server.memory.store.decision_purge import HeldRecord
from server.memory.store.pg_memory import AdmissionContendedError

KEY = ("eng", sd.EXTRACTOR_AGENT, "-", "-", "decision.launch")
KEYS = ("pk-ana",)
R1 = "00000000-0000-0000-0000-0000000000a1"
R2 = "00000000-0000-0000-0000-0000000000a2"


def _record(**over: Any) -> str:
    return json.dumps(
        {
            "outcome": "ship on friday",
            "owner": "Ana Ruiz",
            "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana"]}),
            **over,
        }
    )


async def test_each_kept_record_is_rewritten_once_from_the_version_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [[HeldRecord(R1, 4, "superseded", _record()), HeldRecord(R2, 7, "active", _record())]]
    asked: list[dict[str, Any]] = []
    writes: list[tuple[dict[str, Any], bool]] = []

    async def records_holding(org: str, ns: str, key: str, person_keys: Any, ids: Any, **kw: Any):
        asked.append({"keys": list(person_keys), "ids": sorted(ids), "after": kw["after"]})
        return pages.pop(0) if pages else []

    async def restamp_records(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any):
        writes.append((dict(changes), kw["scrub"]))
        return len(changes) - 1

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    left = await sd.restamp_kept("acme", KEY, {R1}, person_keys=KEYS)
    # One record moved since its read: the caller runs it again.
    assert left == 1
    assert asked[0] == {"keys": ["pk-ana"], "ids": [R1], "after": sd._FIRST_RECORD}
    [(changes, scrub)] = writes
    assert scrub is True
    assert {rid: c.read_version for rid, c in changes.items()} == {R1: 4, R2: 7}
    assert changes[R1].record_json["outcome"] == "" and changes[R1].record_json["scrubbed"]
    assert changes[R2].record_json["outcome"] == "ship on friday"
    for c in changes.values():
        assert json.loads(str(c.record_json["owner_ref"]))["keys"] == []
        assert c.record_json["owner"] == "Ana Ruiz"


async def test_a_kept_decision_with_nothing_to_rewrite_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def records_holding(*_a: Any, **_kw: Any) -> list[HeldRecord]:
        return []

    async def restamp_records(*_a: Any, **_kw: Any) -> int:
        raise AssertionError("nothing to rewrite")

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    assert await sd.restamp_kept("acme", KEY, set(), person_keys=KEYS) == 0


async def test_the_people_tags_are_cleared_over_heads_read_again_after_a_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = ("acme", *KEY)
    tags = ["decision", f"decision:owner:{KEYS[0]}", "decision:owner:pk-ben"]
    heads = [SimpleNamespace(tags=tags, version=3), SimpleNamespace(tags=tags, version=5)]
    written: list[list[Any]] = []
    attempts = {"n": 0}

    async def tagged_heads(*_a: Any, **_kw: Any) -> list[Any]:
        return [ident]

    async def rows_by_identity(idents: Any, **_kw: Any) -> dict[Any, Any]:
        return {ident: heads.pop(0)}

    def build(head: Any, *, version: int, tags: list[str]) -> dict[str, Any]:
        return {"over": head.version, "tags": tags}

    async def insert(rows: Any, read: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise AdmissionContendedError("a head was written since its read")
        written.append(list(rows))

    monkeypatch.setattr(sd.purge_store, "tagged_heads", tagged_heads)
    monkeypatch.setattr(sd, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(sd, "build_memory_version_row", build)
    monkeypatch.setattr(sd, "version_over", lambda head, version: version)
    monkeypatch.setattr(sd, "insert_versions_over_heads", insert)
    assert await sd.clear_people("acme", KEY, KEYS) == 1
    assert written == [[{"over": 5, "tags": ["decision", "decision:owner:pk-ben"]}]]
