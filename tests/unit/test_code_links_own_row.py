"""A memory's code links are joined to the stored row they were made from by its identity
and its memory_id, never by the id alone. A shared row and a person's kept version in the
derived shadow, or a copy restored into the namespace under another agent, can hold one
memory_id with the same text, files, repository and user, so the same inputs hash: each
test reads a world with the shared row alone and one with the other row beside it, and a
reader served the shared row alone gets the same answer, and the worker the same writes,
in both."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.code.domain.anchor import Definition
from server.code.domain.declaration import fingerprint_version
from server.memory.app import code_link_pass, code_link_reads, code_links, code_state
from server.memory.app import code_plane_reads as lessons
from server.memory.store import code_links as store
from server.memory.store.rows import _hydrate

_MID = "00000000-0000-0000-0000-000000000001"
_SHA = "a" * 64
_FILES = ["src/a.py"]
_CNS = "code-a"
_QN = "src.a::Reader::read"
_SHARED = {"namespace": "n", "agent": "a", "user_id": "u", "session_id": "-", "memory_key": "k"}
# a person's kept version: the shared row's identity and id, stored in the derived shadow
_KEPT = _SHARED | {"namespace": "n~derived"}
# a copy restored into the same namespace under another agent keeps the id too
_RESTORED = _SHARED | {"agent": "b"}
_OTHERS = {"kept_version": _KEPT, "restored_copy": _RESTORED}


def _link(who: dict[str, str], state: str, **over: Any) -> store.LinkRow:
    """A link made from the row `who` names, as it is now: its inputs are the shared
    row's, which the other row shares."""
    return store.LINK_COLS | {
        "org": "o",
        **who,
        "memory_id": _MID,
        "code_namespace": _CNS,
        "path": "src/a.py",
        "qualified_name": _QN,
        "anchored_path": "src/a.py",
        "anchored_name": _QN,
        "inputs_hash": code_link_reads.inputs_hash(_SHA, _FILES, _CNS, "u"),
        "fingerprint_version": fingerprint_version(),
        "state": state,
        "version": 1,
        **over,
    }


def _head(who: dict[str, str], **over: Any) -> dict[str, Any]:
    """A stored row in the link worker's head shape (`store._HEADS`)."""
    return {
        "org": "o",
        **who,
        "mid": _MID,
        "value": "`Reader.read` buffers the whole file",
        "sha": _SHA,
        "tags": ["repo:a"],
        "files": _FILES,
        "status": "active",
        "tombstoned_at": None,
        "pinned": False,
        "lock_mode": "",
        "lock_until": None,
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "confirmed_at": None,
        **over,
    }


# ---- memory.get: the code state of the row a read serves ----------------------------------


def _served_row() -> Any:
    return _hydrate(
        {
            "org": "o",
            **_SHARED,
            "memory_id": _MID,
            "memory_type": "semantic",
            "value": '"v"',
            "confidence": 1.0,
            "version": 1,
            "created_at": "2026-09-19 00:00:00",
            "expires_at": None,
            "on_expire": "",
            "tombstoned_at": None,
            "source_class": "asserted",
            "status": "active",
            "pinned": False,
            "run_id": "-",
            "source_trace": "",
            "tags": ["repo:a"],
            "entities": [],
            "files": _FILES,
            "content_sha256": _SHA,
            "evidence_count": 0,
            "recall_count": 0,
            "last_recalled_at": None,
        }
    )


async def _read_states(monkeypatch: pytest.MonkeyPatch, stored: list[store.LinkRow]) -> Any:
    async def for_memories(org: str, ids: list[str]) -> list[store.LinkRow]:
        return [dict(a) for a in stored if a["memory_id"] in ids]  # type: ignore[misc]

    async def readable(org: str, namespaces: set[str]) -> set[str]:
        return namespaces

    monkeypatch.setattr(code_state.store, "for_memories", for_memories)
    monkeypatch.setattr(code_state.code, "code_namespaces", lambda: [_CNS])
    monkeypatch.setattr(code_state, "readable_namespaces", readable)
    monkeypatch.setattr(code_state, "code_namespace_for", lambda org, ns, tags: _CNS)
    states = await code_state.read_states("memory.get", "o", [_served_row()], within_s=None)
    return {
        mid: (s.code_state, s.changed_since, [(a["path"], a["state"]) for a in s.links])
        for mid, s in states.items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("other", list(_OTHERS))
async def test_memory_get_serves_the_code_state_of_the_row_it_read_alone(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    mine = _link(_SHARED, "changed", changed_since="c" * 40)
    theirs = _link(_OTHERS[other], "missing", path="src/b.py", changed_since="d" * 40)
    alone = await _read_states(monkeypatch, [mine])
    beside = await _read_states(monkeypatch, [theirs, mine])
    assert alone == {_MID: ("changed", "c" * 40, [("src/a.py", "changed")])}
    assert beside == alone


# ---- a symbol's lessons ----------------------------------------------------------------------


async def _symbol_lessons(
    monkeypatch: pytest.MonkeyPatch, stored: list[store.LinkRow]
) -> list[dict[str, Any]]:
    """The lessons of `_QN` for a reader served the shared row alone: the other row's head
    and its row are left out of every read made for that reader."""
    from server.code.app import memory_links
    from server.memory.store import code_plane_reads as reads

    readable = {tuple(_SHARED.values())}
    asked: list[list[Any]] = []

    async def for_paths(org, cns, paths, *, include_former, namespaces):
        return [dict(a) for a in stored]

    async def heads_by_identity(org, memories, *, scope):
        asked.append(sorted(memories))
        return [_head(_SHARED)] if any(m[:5] in readable for m in memories) else []

    async def head(org, cns):
        return "h" * 40

    async def at(org, cns, head, paths, qualified_name):
        return {("src/a.py", _QN): Definition("src/a.py", _QN, "read", body_hash="h1")}

    async def served(org, nss, memories, *, limit, changed):
        row = {
            "mid": _MID,
            "memory_id": _MID,
            **_SHARED,
            "content_sha256": _SHA.encode(),
            "files": _FILES,
            "tags": ["repo:a"],
            "excerpt": "Reader.read buffers the whole file",
            "pinned": 0,
            "confidence": 1.0,
            "created_at": datetime(2026, 3, 2),
            "source_class": "asserted",
        }
        return [row] if any(m[:5] in readable for m in memories) else []

    async def lesson_names(org, namespaces):
        return ["n", "n~derived"]

    monkeypatch.setattr(store, "for_paths", for_paths)
    monkeypatch.setattr(store, "heads_by_identity", heads_by_identity)
    monkeypatch.setattr(memory_links, "indexed_head", head)
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: _CNS)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda org, ns, tags: _CNS)
    monkeypatch.setattr(lessons, "_definitions_at", at)
    monkeypatch.setattr(lessons, "lesson_names", lesson_names)
    monkeypatch.setattr(reads, "served_excerpts", served)
    out = await lessons.lessons_for_symbol(
        "o", _CNS, qualified_name=_QN, paths=["src/a.py"], namespaces=["n"]
    )
    return [{k: v for k, v in lesson.items() if k != "use_guidance"} for lesson in out]


@pytest.mark.asyncio
@pytest.mark.parametrize("other", list(_OTHERS))
async def test_a_symbol_lesson_is_read_from_the_links_of_its_own_row(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """The shared row's link saw its code change; the other row's, made later at the same
    place, reads fresh, and comes first in the stored order."""
    mine = _link(
        _SHARED, "changed", body_hash="h0", changed_since="c" * 40, anchored_commit="1" * 40
    )
    theirs = _link(_OTHERS[other], "fresh", body_hash="h1", anchored_commit="2" * 40)
    alone = await _symbol_lessons(monkeypatch, [mine])
    beside = await _symbol_lessons(monkeypatch, [theirs, mine])
    assert [(x["code_state"], x["rev"], x["changed_since"]) for x in alone] == [
        ("changed", "1" * 12, "c" * 40)
    ]
    assert beside == alone


# ---- the link worker -------------------------------------------------------------------------


async def _worker_writes(
    monkeypatch: pytest.MonkeyPatch,
    heads: list[dict[str, Any]],
    stored: list[store.LinkRow],
    *,
    page: bool,
) -> tuple[list[tuple[str, ...]], list[list[str]]]:
    """What one pass over `heads` writes, each row by the identity it names and whether
    it is a tombstone, and the memories it asks to link, by key and namespace."""
    written: list[tuple[str, ...]] = []
    linking: list[list[str]] = []

    async def for_memories(org, ids):
        return [dict(a) for a in stored if a["memory_id"] in ids]

    async def insert(rows):
        written.extend(
            (r["namespace"], r["agent"], r["path"], str(r["tombstoned_at"] is not None))
            for r in rows
        )

    async def link_repository(org, cns, memories, existing, result):
        linking.append(sorted(f"{m['namespace']}/{m['agent']}" for m in memories))
        return [], []

    async def build(org, cns, memories, existing, result, head=None):
        linking.append(sorted(f"{m['namespace']}/{m['agent']}" for m in memories))
        return code_links._Built(org, cns, [])

    async def index_states(pairs, keys):
        return {}

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(store, "for_memories", for_memories)
    monkeypatch.setattr(store, "insert", insert)
    monkeypatch.setattr(code_links, "_link_repository", link_repository)
    monkeypatch.setattr(code_links, "_build", build)
    monkeypatch.setattr(code_links.code, "index_states", index_states)
    monkeypatch.setattr(code_links.event_refs, "extract_page", nothing)
    monkeypatch.setattr(code_links, "code_namespace_for", lambda org, ns, tags: _CNS)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda org, ns, tags: _CNS)
    result = code_link_pass.PassResult()
    if page:
        links = [dict(a) for a in stored]
        await code_links.link_page(code_links.HeadsToLink(heads, links, []), result)  # type: ignore[arg-type]
    else:
        await code_links._link_org("o", heads, result)
    return sorted(written), linking


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [False, True], ids=["clickhouse", "postgres_page"])
@pytest.mark.parametrize("other", list(_OTHERS))
async def test_deleting_the_shared_row_tombstones_its_own_links_alone(
    monkeypatch: pytest.MonkeyPatch, other: str, page: bool
) -> None:
    deleted = _head(_SHARED, tombstoned_at=datetime(2026, 9, 20))
    mine = _link(_SHARED, "fresh")
    theirs = _link(_OTHERS[other], "fresh", path="src/b.py")
    alone = await _worker_writes(monkeypatch, [deleted], [mine], page=page)
    beside = await _worker_writes(monkeypatch, [deleted], [mine, theirs], page=page)
    assert alone == ([("n", "a", "src/a.py", "True")], [])
    assert beside == alone


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [False, True], ids=["clickhouse", "postgres_page"])
@pytest.mark.parametrize("other", list(_OTHERS))
async def test_a_status_write_of_the_shared_row_keeps_its_links_beside_another_rows_older_ones(
    monkeypatch: pytest.MonkeyPatch, other: str, page: bool
) -> None:
    """The other row's links were made from an earlier text of its own: the shared row's
    links still hold, so nothing is linked or written for it."""
    mine = _link(_SHARED, "fresh")
    theirs = _link(_OTHERS[other], "changed", inputs_hash="its earlier text")
    alone = await _worker_writes(monkeypatch, [_head(_SHARED)], [mine], page=page)
    beside = await _worker_writes(monkeypatch, [_head(_SHARED)], [mine, theirs], page=page)
    assert alone == ([], [])
    assert beside == alone
