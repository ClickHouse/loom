"""A memory's code links are joined to the stored row they were made from: the name the
row is stored under, its writer and its memory_id, which the link table's sort key holds
(`store.stored_at`). A shared row and a person's kept version in the derived shadow hold
one memory_id with the same text, files, repository and user, so the same inputs hash.
Each two-worlds test reads a world with the shared row's links alone and one with the
kept version's beside them: a reader served the shared row alone gets the same answer,
and the worker makes the same writes, in both. A copy restored into the namespace under
another agent keeps the id too, and holds link rows of its own."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.code.domain.anchor import Definition
from server.code.domain.declaration import fingerprint_version
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import code_link_pass, code_link_reads, code_links, code_state
from server.memory.app import code_plane_reads as lessons
from server.memory.app import for_file as mff
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store import code_links as store
from server.memory.store.rows import _hydrate
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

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
local_sql = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
# the tombstone a move leaves on its key's row under the old name
_MOVED = {"tombstoned_at": datetime(2026, 9, 20), "source_trace": SUPERSEDED_TRACE}


def _link(who: dict[str, str], state: str, **over: Any) -> store.LinkRow:
    """A link made from the row `who` names, as it is now: its inputs are the shared
    row's, which the kept version shares."""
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
        "source_trace": "",
        "reach_removed": [],
        **over,
    }


# ---- memory.get: the code state of the row a read serves ----------------------------------


def _served_row(who: dict[str, str], sha: str = _SHA) -> Any:
    return _hydrate(
        {
            "org": "o",
            **who,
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
            "content_sha256": sha,
            "evidence_count": 0,
            "recall_count": 0,
            "last_recalled_at": None,
        }
    )


def _code_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def readable(org: str, namespaces: set[str]) -> set[str]:
        return namespaces

    monkeypatch.setattr(code_state.code, "code_namespaces", lambda: [_CNS])
    monkeypatch.setattr(code_state, "readable_namespaces", readable)
    monkeypatch.setattr(code_state, "code_namespace_for", lambda org, ns, tags: _CNS)


async def _get_state(who: dict[str, str] = _SHARED, sha: str = _SHA) -> Any:
    """`memory.get`'s code state of the row `who` names, whose text hashes to `sha`."""
    row = _served_row(who, sha)
    states = await code_state.read_states("memory.get", "o", [row], within_s=None)
    assert set(states) <= {store.stored_at(who | {"memory_id": _MID})}
    return {
        at[-1]: (s.code_state, s.changed_since, [(a["path"], a["state"]) for a in s.links])
        for at, s in states.items()
    }


async def _read_states(monkeypatch: pytest.MonkeyPatch, stored: list[store.LinkRow]) -> Any:
    async def for_memories(org: str, ids: list[str]) -> list[store.LinkRow]:
        return [a for a in stored if a["memory_id"] in ids]

    monkeypatch.setattr(code_state.store, "for_memories", for_memories)
    _code_reads(monkeypatch)
    return await _get_state()


@pytest.mark.asyncio
async def test_memory_get_serves_the_code_state_of_the_row_it_read_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine = _link(_SHARED, "changed", changed_since="c" * 40)
    theirs = _link(_KEPT, "missing", path="src/b.py", changed_since="d" * 40)
    alone = await _read_states(monkeypatch, [mine])
    beside = await _read_states(monkeypatch, [theirs, mine])
    assert alone == {_MID: ("changed", "c" * 40, [("src/a.py", "changed")])}
    assert beside == alone


# ---- a symbol's lessons ----------------------------------------------------------------------


def _lesson_reads(
    monkeypatch: pytest.MonkeyPatch, stored: list[store.LinkRow], served: Any
) -> None:
    """The reads of a symbol's lessons for a reader served the shared namespace's rows
    alone: the heads that decide which links are current are read whatever the request's
    scope, the kept version's among them, and `served` answers `served_excerpts`, which
    serves no row of the kept version."""
    from server.code.app import memory_links
    from server.memory.store import code_plane_reads as reads

    async def for_paths(org, cns, paths, *, include_former, namespaces):
        return [dict(a) for a in stored]

    async def heads_by_identity(org, memories, *, scope):
        return [_head(dict(zip(_SHARED, m[:5], strict=True)), mid=m[5]) for m in memories]

    async def head(org, cns):
        return "h" * 40

    async def at(org, cns, head, paths, qualified_name):
        return {("src/a.py", _QN): Definition("src/a.py", _QN, "read", body_hash="h1")}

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


async def _symbol_lessons(
    limit: int = 3, fields: tuple[str, ...] = ("memory_key", "code_state", "rev", "changed_since")
) -> list[dict[str, Any]]:
    out = await lessons.lessons_for_symbol(
        "o", _CNS, qualified_name=_QN, paths=["src/a.py"], namespaces=["n"], limit=limit
    )
    return [{k: lesson[k] for k in fields} for lesson in out]


def _excerpt(who: dict[str, str]) -> dict[str, Any]:
    """The row `who` names as `served_excerpts` answers it."""
    return {
        "mid": _MID,
        "memory_id": _MID,
        **who,
        "content_sha256": _SHA.encode(),
        "files": _FILES,
        "tags": ["repo:a"],
        "excerpt": "Reader.read buffers the whole file",
        "pinned": 0,
        "confidence": 1.0,
        "created_at": datetime(2026, 3, 2),
        "source_class": "asserted",
    }


@pytest.mark.asyncio
async def test_a_symbol_lesson_is_read_from_the_links_of_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared row's link saw its code change; the kept version's, made later to the
    same definition, reads fresh, and comes first in the stored order."""

    async def served(org, nss, memories, *, limit, changed):
        return [_excerpt(_SHARED)] if any(m[0] == "n" for m in memories) else []

    mine = _link(
        _SHARED, "changed", body_hash="h0", changed_since="c" * 40, anchored_commit="1" * 40
    )
    theirs = _link(_KEPT, "fresh", body_hash="h1", anchored_commit="2" * 40)
    _lesson_reads(monkeypatch, [mine], served)
    alone = await _symbol_lessons()
    _lesson_reads(monkeypatch, [theirs, mine], served)
    beside = await _symbol_lessons()
    assert alone == [
        {"memory_key": "k", "code_state": "changed", "rev": "1" * 12, "changed_since": "c" * 40}
    ]
    assert beside == alone


@pytest.mark.asyncio
async def test_a_kept_versions_lesson_takes_nothing_from_the_shared_rows_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader served the kept version alone: the lesson read serves its row, not the
    shared row. The shared row's link, first in the stored order, saw its code change and
    holds a correction judged against the code there; the kept version's own link reads
    fresh. The kept version's lesson has its own link's state and revision and no
    correction, whether the shared row's link is stored or not."""

    async def served(org, nss, memories, *, limit, changed):
        return [_excerpt(_KEPT)] if any(m[0] == "n~derived" for m in memories) else []

    mine = _link(_KEPT, "fresh", body_hash="h1", anchored_commit="2" * 40)
    theirs = _link(
        _SHARED,
        "changed",
        body_hash="h0",
        checked_hash="h1",
        judged_hash="h1",
        suggestion="Read the file in chunks.",
        changed_since="c" * 40,
        anchored_commit="1" * 40,
    )
    fields = ("memory_key", "namespace", "code_state", "rev", "changed_since", "suggestion")
    _lesson_reads(monkeypatch, [mine], served)
    alone = await _symbol_lessons(fields=fields)
    _lesson_reads(monkeypatch, [theirs, mine], served)
    beside = await _symbol_lessons(fields=fields)
    assert alone == [
        {
            "memory_key": "k",
            "namespace": "n~derived",
            "code_state": "fresh",
            "rev": "2" * 12,
            "changed_since": "",
            "suggestion": "",
        }
    ]
    assert beside == alone


_OTHER = "00000000-0000-0000-0000-000000000002"


@local_sql
@pytest.mark.asyncio
async def test_a_kept_versions_changed_code_ranks_no_lesson_of_its_shared_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """More rows link the symbol than the answer serves: the shared row, the most
    confident, and another fresh row. The kept version's link, first in the stored order,
    saw its code change. Ranking puts a memory whose code changed last; the kept version
    is not served, so it neither ranks the shared row down nor cuts it."""
    from server.memory.store import code_plane_reads as reads

    ch = KeptCH(tmp_path, ddl("memory"))
    rows = ((_MID, "k", 1.0), (_OTHER, "other", 0.5))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, tags, files, confidence, content_sha256) VALUES "
        + ", ".join(
            f"('o', 'n', 'a', 'u', '-', '{key}', '{mid}', 'v', 1, ['repo:a'], ['src/a.py'], "
            f"{confidence}, '{_SHA}')"
            for mid, key, confidence in rows
        )
    )
    original = reads.served_excerpts

    async def served(org, nss, memories, *, limit, changed):
        return await original(org, nss, memories, limit=limit, changed=changed, ch=ch)

    fresh = {"body_hash": "h1", "anchored_commit": "1" * 40}
    mine = _link(_SHARED, "fresh", **fresh)
    other = _link(_SHARED | {"memory_key": "other"}, "fresh", memory_id=_OTHER, **fresh)
    theirs = _link(_KEPT, "changed", body_hash="h0", changed_since="c" * 40)
    _lesson_reads(monkeypatch, [mine, other], served)
    alone = await _symbol_lessons(limit=1)
    _lesson_reads(monkeypatch, [theirs, mine, other], served)
    beside = await _symbol_lessons(limit=1)
    assert alone == [
        {"memory_key": "k", "code_state": "fresh", "rev": "1" * 12, "changed_since": ""}
    ]
    assert beside == alone


# ---- memory.for_file ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_file_read_gives_a_kept_version_its_own_code_state_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader served the kept version alone, who reads its label set in the shadow,
    finds it through its files. The file read takes the links stored under the names it
    reads rows of (`for_paths` with `namespaces`, `label_scope.read_names`): the shared
    row's changed link and the kept version's own link, stored under the shadow. The kept
    version shows its own link's state, whether the shared row's link is stored or not.
    The shadow's name indexes no repository, so the kept version is linked to `_CNS` by
    its `repo:` tag, as the linking pass links it (`code_namespace_for`)."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from tests.unit.ch_fake import RecordingCH

    kept = f"{_CNS}~derived"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, shadows={kept: (1,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    row = {
        **_SHARED,
        "namespace": kept,
        "memory_id": _MID,
        "memory_type": "semantic",
        "value": '"Reader.read buffers the whole file"',
        "tags": ["repo:a"],
        "files": _FILES,
        "confidence": 1.0,
        "pinned": 0,
        "status": "active",
        "updated_at": datetime(2026, 9, 11, 12, 0),
        "created_at": datetime(2026, 3, 2, 9, 0),
        "matched_files": _FILES,
        "source_class": "asserted",
        "content_sha256": _SHA,
    }
    RecordingCH().on("FROM loom.memory FINAL", [row]).install(
        monkeypatch, "server.memory.app.for_file"
    )
    inputs = code_link_reads.inputs_hash(_SHA, _FILES, _CNS, "u")
    mine = _link(_SHARED | {"namespace": kept}, "fresh", inputs_hash=inputs)
    theirs = _link(
        _SHARED | {"namespace": _CNS},
        "changed",
        inputs_hash=inputs,
        changed_since="c" * 40,
        anchored_commit="1" * 40,
    )
    asked: list[list[str]] = []

    async def heads(org: str, memories: list[Any], *, scope: Any) -> list[dict[str, Any]]:
        # each row's head holds: its links are current
        return [
            _head(dict(zip(_SHARED, m[:5], strict=True)), mid=m[5], files=_FILES) for m in memories
        ]

    async def readable(org: str, nss: set[str]) -> set[str]:
        return set(nss)

    def repository(org: str, ns: str, tags: list[str]) -> str:
        """The code namespace indexes `_CNS`; any other name takes it from a `repo:a` tag."""
        return _CNS if ns == _CNS or "repo:a" in tags else ""

    monkeypatch.setattr(store, "heads_by_identity", heads)
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", repository)
    monkeypatch.setattr("server.code.app.memory_links.trunk_namespace", lambda org, ns: _CNS)
    request = MemoryForFileInput(org="o", namespace=_CNS, path="src/a.py", extra_namespaces=[_CNS])

    async def hit(stored: list[store.LinkRow]) -> tuple[Any, ...]:
        async def for_paths(*_: Any, namespaces: list[str], **__: Any) -> list[store.LinkRow]:
            asked.append(list(namespaces))
            return [dict(a) for a in stored if a["namespace"] in namespaces]  # type: ignore[misc]

        monkeypatch.setattr(store, "for_paths", for_paths)
        (only,) = (await mff.handle_memory_for_file(request)).hits
        return only.memory_key, only.code_state, only.code_moved

    assert await hit([mine]) == ("k", "fresh", [])
    assert await hit([theirs, mine]) == ("k", "fresh", [])
    assert asked == [[_CNS, kept], [_CNS, kept]]


@pytest.mark.asyncio
async def test_a_path_lesson_is_left_out_by_the_links_of_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose chunk names another definition of the file is left out of a symbol's
    path lessons once its links confirm it: the shared row's link resolves to that other
    definition. The kept version's link of the same id is incomplete, which leaves its own
    row in, never the shared row."""
    from server.memory.app import path_lessons

    hit = _SHARED | {"memory_id": _MID, "code_symbols": ["src.a::Writer::write"]}
    mine = _link(_SHARED, "fresh", qualified_name="src.a::Writer::write")
    theirs = _link(_KEPT, "fresh", complete=0)

    async def omitted(stored: list[store.LinkRow]) -> set[tuple[str, store.StoredAt]]:
        async def for_memories(org: str, ids: list[str]) -> list[store.LinkRow]:
            return [dict(a) for a in stored if a["memory_id"] in ids]  # type: ignore[misc]

        monkeypatch.setattr(path_lessons.code_links, "for_memories", for_memories)
        return await path_lessons._confirmed_omissions(
            "o", _CNS, [("src/a.py", hit)], {"src/a.py": {"Reader.read"}}, {"src/a.py"}, 5, None
        )

    alone = await omitted([mine])
    beside = await omitted([theirs, mine])
    assert beside == alone
    assert alone == {("src/a.py", ("n", "a", "u", "-", "k", _MID))}


# ---- curation: the inputs of the live head's links ------------------------------------------


@pytest.mark.asyncio
async def test_a_curated_rows_live_link_inputs_are_those_of_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redact keeps the links made from the live head's inputs. The kept version holds
    another text under the same id and comes first in the heads read: the shared row's
    inputs are its own, whether the kept version's head is read beside it or not."""
    from server.memory.app import curation

    shared = _head(_SHARED)
    kept = _head(_KEPT, value="another text", sha="b" * 64)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda org, ns, tags: _CNS)

    async def inputs(heads: list[dict[str, Any]]) -> str:
        async def memory_heads(org: str, ids: list[str]) -> list[dict[str, Any]]:
            return [dict(h) for h in heads if h["mid"] in ids]

        monkeypatch.setattr(store, "memory_heads", memory_heads)
        return await curation._live_link_inputs("o", _served_row(_SHARED))

    alone = await inputs([shared])
    beside = await inputs([kept, shared])
    assert alone == code_link_reads.inputs_now("o", shared)
    assert alone != code_link_reads.inputs_now("o", kept)
    assert beside == alone


# ---- the link worker -------------------------------------------------------------------------


def _summary(r: store.LinkRow) -> tuple[Any, ...]:
    return (
        r["namespace"],
        r["path"],
        r["state"],
        r["changed_since"],
        r["covered"],
        r["tombstoned_at"] is not None,
    )


async def _worker_writes(
    monkeypatch: pytest.MonkeyPatch,
    heads: list[dict[str, Any]],
    stored: list[store.LinkRow],
    *,
    page: bool,
    now: list[dict[str, Any]] | None = None,
) -> tuple[list[tuple[Any, ...]], list[list[str]], list[store.LinkRow]]:
    """What one pass over `heads` writes (`_summary` of each row), the memories it asks to
    link by namespace and agent, and the rows written. `now` is what a read of the rows
    after the pass's insert finds, `heads` unless given."""
    written: list[store.LinkRow] = []
    linking: list[list[str]] = []
    again = heads if now is None else now

    async def for_memories(org, ids):
        return [dict(a) for a in stored if a["memory_id"] in ids]

    async def for_memories_in(pairs):
        return [dict(a) for a in stored if (a["org"], a["memory_id"]) in pairs]

    async def memory_heads(org, ids):
        return [dict(h) for h in again if h["mid"] in ids]

    async def memory_heads_in(keys):
        return [dict(h) for h in again if (h["org"], h["namespace"], h["mid"]) in keys]

    async def insert(rows):
        written.extend(rows)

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
    monkeypatch.setattr(store, "for_memories_in", for_memories_in)
    monkeypatch.setattr(store, "memory_heads", memory_heads)
    monkeypatch.setattr(store, "memory_heads_in", memory_heads_in)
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
    return sorted(_summary(r) for r in written), linking, written


_PASSES = pytest.mark.parametrize("page", [False, True], ids=["clickhouse", "postgres_page"])


@pytest.mark.asyncio
@_PASSES
async def test_deleting_the_shared_row_tombstones_its_own_links_alone(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    deleted = _head(_SHARED, tombstoned_at=datetime(2026, 9, 20))
    mine = _link(_SHARED, "fresh")
    theirs = _link(_KEPT, "fresh", path="src/b.py")
    alone = await _worker_writes(monkeypatch, [deleted], [mine], page=page)
    beside = await _worker_writes(monkeypatch, [deleted], [mine, theirs], page=page)
    assert alone[:2] == ([("n", "src/a.py", "fresh", "", 0, True)], [])
    assert beside[:2] == alone[:2]


@pytest.mark.asyncio
@_PASSES
async def test_a_status_write_of_the_shared_row_keeps_its_links_beside_its_kept_versions(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The kept version's links were made from an earlier text of its own: the shared
    row's links still hold, so nothing is linked or written for it."""
    mine = _link(_SHARED, "fresh")
    theirs = _link(_KEPT, "changed", inputs_hash="its earlier text")
    alone = await _worker_writes(monkeypatch, [_head(_SHARED)], [mine], page=page)
    beside = await _worker_writes(monkeypatch, [_head(_SHARED)], [mine, theirs], page=page)
    assert alone[:2] == ([], [])
    assert beside[:2] == alone[:2]


# a changed callee the link recorded
_CALLEE = {
    "path": "src/b.py",
    "name": "src.b::limit",
    "commit": "d" * 40,
    "at": datetime(2026, 9, 1),
}
_MARKED = {
    "changed_since": "c" * 40,
    "covered": 1,
    "body_hash": "h0",
    "anchored_commit": "1" * 40,
    "deps_changed": [_CALLEE],
    "deps_more": 2,
}
# every other column a check of the code left on the link
_FOLLOWED = {
    "checked_hash": "h1",
    "checked_commit": "e" * 40,
    "checked_path": "src/a.py",
    "checked_at": datetime(2026, 9, 3),
    "changed_at": datetime(2026, 9, 2),
    "start_line": 3,
    "end_line": 9,
    "anchored_hash": "h0",
    "baseline_commit": "f" * 40,
    "baseline_path": "src/a.py",
    "baseline_name": _QN,
    "suggestion": "Read the file in chunks.",
    "judged_hash": "h1",
    "policy_due": 1,
    "complete": 0,
    "deps_checked_commit": "e" * 40,
}


@pytest.mark.asyncio
@_PASSES
async def test_a_row_moved_to_the_other_name_with_its_text_keeps_its_links_state(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """A labelled restatement stores the key in the derived shadow and tombstones its
    version under the target, both in one pass. The shadow's row takes the target's
    links, their state, baseline, `changed_since` and changed callees as they were, left
    for the follow engine to check (`covered` 0), and the target's links are tombstoned.
    Run again over what the pass wrote, the pass writes nothing more."""
    left = _head(_SHARED, **_MOVED)
    moved = _head(_KEPT)
    was = _link(_SHARED, "changed", **_MARKED, **_FOLLOWED)
    rows, linking, written = await _worker_writes(monkeypatch, [left, moved], [was], page=page)
    assert (rows, linking) == (
        [
            ("n", "src/a.py", "changed", "c" * 40, 1, True),
            ("n~derived", "src/a.py", "changed", "c" * 40, 0, False),
        ],
        [],
    )
    (copied,) = [r for r in written if r["namespace"] == "n~derived"]
    # the copy is the link as it was, under the moved row's identity, at a version of its own
    apart = {*_KEPT, "covered", "version"}
    assert {c: v for c, v in copied.items() if c not in apart} == {
        c: v for c, v in was.items() if c not in apart
    }
    assert {c: copied[c] for c in _KEPT} == _KEPT  # type: ignore[literal-required]
    assert (copied["covered"], copied["version"] > was["version"]) == (0, True)
    live = [r for r in written if r["tombstoned_at"] is None]
    assert await _worker_writes(monkeypatch, [left, moved], live, page=page) == ([], [], [])


@pytest.mark.asyncio
@_PASSES
async def test_a_moved_row_read_before_its_old_names_tombstone_keeps_its_links_state(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The row under the new name comes first, before the pass over the old name's
    tombstone: the head read finds the old name's row deleted, so the row takes copies of
    the old name's links, which stay until the pass that reads that tombstone drops them."""
    was = _link(_SHARED, "changed", **_MARKED)
    left = _head(_SHARED, **_MOVED)
    moved = _head(_KEPT)
    first = await _worker_writes(monkeypatch, [moved], [was], page=page, now=[left, moved])
    assert first[:2] == ([("n~derived", "src/a.py", "changed", "c" * 40, 0, False)], [])
    after = await _worker_writes(monkeypatch, [left], [was, *first[2]], page=page)
    assert after[:2] == ([("n", "src/a.py", "changed", "c" * 40, 1, True)], [])


@pytest.mark.asyncio
@_PASSES
async def test_a_row_rewritten_while_its_links_were_copied_is_linked_again(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The row moved to the derived shadow is rewritten after the pass read it and before
    its copies of the old name's links landed: the pass reads the row again, as it reads
    the rows it links, and links the new text."""
    was = _link(_SHARED, "changed", **_MARKED)
    left = _head(_SHARED, **_MOVED)
    rewritten = _head(_KEPT, sha="b" * 64)
    rows, linking, _ = await _worker_writes(
        monkeypatch, [_head(_KEPT)], [was], page=page, now=[left, rewritten]
    )
    assert (rows, linking) == (
        [("n~derived", "src/a.py", "changed", "c" * 40, 0, False)],
        [["n~derived/a"]],
    )


@pytest.mark.asyncio
@_PASSES
@pytest.mark.parametrize("who", [_SHARED, _KEPT], ids=["shared", "kept"])
async def test_a_row_beside_a_live_row_of_its_id_under_the_other_name_takes_no_copy(
    monkeypatch: pytest.MonkeyPatch, page: bool, who: dict[str, str]
) -> None:
    """The shared row written again after a delete that left the kept version live, or a
    kept version written with the shared row's text while that row is live: the other
    row's links, made from the same text, hold that row's code state. In a world without
    them and in one with them, the row is linked from its own text and nothing is copied."""
    other = _KEPT if who == _SHARED else _SHARED
    written = _head(who)
    live = [written, _head(other)]
    theirs = _link(other, "changed", **_MARKED)
    alone = await _worker_writes(monkeypatch, [written], [], page=page, now=live)
    beside = await _worker_writes(monkeypatch, [written], [theirs], page=page, now=live)
    assert alone[:2] == ([], [[f"{who['namespace']}/a"]])
    assert beside[:2] == alone[:2]


@pytest.mark.asyncio
@_PASSES
@pytest.mark.parametrize("who", [_SHARED, _KEPT], ids=["shared", "kept"])
@pytest.mark.parametrize("first", [True, False], ids=["with_the_delete", "before_the_delete"])
async def test_a_row_beside_a_row_of_its_id_deleted_under_the_other_name_takes_no_copy(
    monkeypatch: pytest.MonkeyPatch, page: bool, who: dict[str, str], first: bool
) -> None:
    """The other row was deleted, not left by a move, in the batch that wrote this one: a
    person's delete of their kept version beside the shared row rewritten with its text,
    or a delete of the shared row beside a kept version written with its text. The pass
    reads the delete with the row, or reads the row first and finds the delete in its
    head read. The deleted row's links hold that row's code state: the row is linked from
    its own text and nothing is copied, as beside the row while it was live."""
    other = _KEPT if who == _SHARED else _SHARED
    written = _head(who)
    deleted = _head(other, tombstoned_at=datetime(2026, 9, 20))
    theirs = _link(other, "changed", **_MARKED, **_FOLLOWED)
    batch = [deleted, written] if first else [written]
    rows, linking, _ = await _worker_writes(
        monkeypatch, batch, [theirs], page=page, now=[deleted, written]
    )
    dropped = [(other["namespace"], "src/a.py", "changed", "c" * 40, 1, True)] if first else []
    assert (rows, linking) == (dropped, [[f"{who['namespace']}/a"]])


@pytest.mark.asyncio
@_PASSES
async def test_a_row_whose_id_holds_no_head_under_the_other_name_takes_no_copy(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The other name holds links of the id made from the row's inputs and no head: no
    tombstone says a move left them there, so the row is linked from its own text and
    nothing is copied."""
    was = _link(_SHARED, "changed", **_MARKED)
    moved = _head(_KEPT)
    rows, linking, _ = await _worker_writes(monkeypatch, [moved], [was], page=page, now=[moved])
    assert (rows, linking) == ([], [["n~derived/a"]])


@pytest.mark.asyncio
@_PASSES
async def test_a_moves_tombstone_beside_another_writers_head_of_its_name_and_id_gives_its_copy(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The old name holds the move's tombstone and a live row of another writer at the same
    name and id (a copy restored there under another agent). The link tables' sort keys
    hold the writer, so that row's links are its own, made from its own text, and none of
    the links the moved row left are that row's: the moved row takes copies of its own
    writer's links, as beside no other row."""
    was = _link(_SHARED, "changed", **_MARKED)
    moved = _head(_KEPT)
    now = [_head(_SHARED, **_MOVED), _head(_RESTORED), moved]
    rows, linking, _ = await _worker_writes(monkeypatch, [moved], [was], page=page, now=now)
    assert (rows, linking) == ([("n~derived", "src/a.py", "changed", "c" * 40, 0, False)], [])


@pytest.mark.asyncio
@_PASSES
@pytest.mark.parametrize("theirs_left", [True, False], ids=["moved", "live"])
async def test_another_writers_row_of_the_id_in_the_target_neither_gives_copies_nor_keeps_them_back(
    monkeypatch: pytest.MonkeyPatch, page: bool, theirs_left: bool
) -> None:
    """A copy restored into the target under another agent holds links made from the moved
    row's text. Left by a move of its own, its links go to no row of another writer: the
    moved row, whose own writer holds no head and no link in the target, is linked from its
    own text. Live beside the moved row's tombstone, it keeps the moved row from none of its
    own writer's links, and its own links are copied nowhere."""
    theirs = _link(_RESTORED, "changed", **_MARKED, path="src/b.py")
    moved = _head(_KEPT)
    if theirs_left:
        now, stored = [_head(_RESTORED, **_MOVED), moved], [theirs]
        expected: tuple[list[tuple[Any, ...]], list[list[str]]] = ([], [["n~derived/a"]])
    else:
        was = _link(_SHARED, "changed", **_MARKED)
        now, stored = [_head(_SHARED, **_MOVED), _head(_RESTORED), moved], [was, theirs]
        expected = ([("n~derived", "src/a.py", "changed", "c" * 40, 0, False)], [])
    rows, linking, written = await _worker_writes(monkeypatch, [moved], stored, page=page, now=now)
    assert (rows, linking) == expected
    assert {(r["agent"], r["path"]) for r in written} <= {("a", "src/a.py")}


@pytest.mark.asyncio
@_PASSES
@pytest.mark.parametrize("first", [True, False], ids=["with_the_tombstone", "before_it"])
async def test_a_row_restored_in_the_target_over_a_hidden_move_takes_none_of_its_state(
    monkeypatch: pytest.MonkeyPatch, page: bool, first: bool
) -> None:
    """A labelled restatement moved the shared row to the derived shadow. A caller who does
    not read the moved row's label is served the old name's tombstone and restores it, and
    the restore tombstones the moved row with the move's trace. The moved row's links hold
    a code state every reader of the target would be served: the restored row is linked
    from its own text and nothing is copied. A declassification and `namespace.restore`
    bring a row from the shadow into the target the same way."""
    restored = _head(_SHARED)
    left = _head(_KEPT, **_MOVED)
    theirs = _link(_KEPT, "changed", **_MARKED, **_FOLLOWED)
    batch = [left, restored] if first else [restored]
    rows, linking, _ = await _worker_writes(
        monkeypatch, batch, [theirs], page=page, now=[left, restored]
    )
    dropped = [("n~derived", "src/a.py", "changed", "c" * 40, 1, True)] if first else []
    assert (rows, linking) == (dropped, [["n/a"]])


@pytest.mark.asyncio
@_PASSES
@pytest.mark.parametrize("first", [True, False], ids=["with_the_tombstone", "before_it"])
async def test_a_row_restored_in_the_shadow_over_a_target_row_with_a_removal_takes_none_of_its_state(
    monkeypatch: pytest.MonkeyPatch, page: bool, first: bool
) -> None:
    """A caller who reads the shadow row's label and does not hold a removal entry of the
    target row restores the shadow row, or `namespace.restore` brings it back: the restore
    tombstones the target row it was not served with the move's trace, as private work.
    That row's links hold its code state and tell that it existed, and a reader of the
    shadow row may not hold its removal entry: the shadow row is linked from its own text
    and nothing is copied, as is a labelled restatement of a target row that carries a
    removal entry."""
    left = _head(_SHARED, **_MOVED, reach_removed=["x#1:r"])
    restored = _head(_KEPT)
    was = _link(_SHARED, "changed", **_MARKED, **_FOLLOWED)
    batch = [left, restored] if first else [restored]
    rows, linking, _ = await _worker_writes(
        monkeypatch, batch, [was], page=page, now=[left, restored]
    )
    dropped = [("n", "src/a.py", "changed", "c" * 40, 1, True)] if first else []
    assert (rows, linking) == (dropped, [["n~derived/a"]])


@pytest.mark.asyncio
@_PASSES
async def test_a_row_moved_with_another_text_is_linked_anew(
    monkeypatch: pytest.MonkeyPatch, page: bool
) -> None:
    """The old name's links were made from another text: the moved row is linked from its
    own, and the old name's links are tombstoned."""
    left = _head(_SHARED, **_MOVED)
    moved = _head(_KEPT, sha="b" * 64)
    was = _link(_SHARED, "changed", **_MARKED)
    rows, linking, _ = await _worker_writes(monkeypatch, [left, moved], [was], page=page)
    assert (rows, linking) == ([("n", "src/a.py", "changed", "c" * 40, 1, True)], [["n~derived/a"]])


# ---- a copy restored into the namespace under another agent ---------------------------------


def _relinked_at(path: str) -> tuple[list[str], Any]:
    """The agents of the memories a pass links, and a `_link_repository` that links each
    to `_QN` in `path` at the head and tombstones the other links `existing` holds for
    it, as `_link` does."""
    linked: list[str] = []

    async def link_repository(org, cns, memories, existing, result):
        linked.extend(m["agent"] for m in memories)
        made = [code_links._link_row(m, cns, path, _QN, "h" * 40) for m in memories]
        gone = [
            a
            for m in memories
            for a in existing.get(store.stored_at(m), [])
            if (a["path"], a["qualified_name"]) != (path, _QN)
        ]
        await store.insert(made + store.tombstones(gone))
        return [], [store.stored_at(m) for m in memories]

    return linked, link_repository


@local_sql
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sha", "path"),
    [(_SHA, "src/a.py"), ("b" * 64, "src/a.py"), ("b" * 64, "src/b.py")],
    ids=["same_text", "same_code", "other_code"],
)
async def test_a_restored_copy_holds_links_apart_from_the_originals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sha: str, path: str
) -> None:
    """The copy restored into the namespace under another agent, with the original's text
    or rewritten, holds no link of its own, and the pass links its text to the code the
    original's link is at, or to other code. Through a merge of the link table's parts,
    the original reads the code state it had and the copy the state of the links made
    from its own text."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    linked, link_repository = _relinked_at(path)
    monkeypatch.setattr(code_links, "_link_repository", link_repository)
    monkeypatch.setattr(code_links, "code_namespace_for", lambda org, ns, tags: _CNS)
    _code_reads(monkeypatch)
    await store.insert([store.link_row(_link(_SHARED, "changed", changed_since="c" * 40))])
    before = await _get_state()
    copy = _head(_RESTORED, sha=sha)
    await code_links._link_org("o", [copy], code_link_pass.PassResult(), rereads=0)
    await ch.execute("OPTIMIZE TABLE loom.memory_code_links FINAL")
    assert linked == ["b"]
    assert await _get_state() == before == {_MID: ("changed", "c" * 40, [("src/a.py", "changed")])}
    assert await _get_state(_RESTORED, sha) == {_MID: ("fresh", "", [(path, "fresh")])}


@local_sql
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left", "arrived", "removed"),
    [(_SHARED, _KEPT, []), (_KEPT, _SHARED, []), (_SHARED, _KEPT, ["x#1:r"])],
    ids=["into_the_shadow", "into_the_target", "into_the_shadow_over_a_removal"],
)
async def test_a_moved_row_keeps_its_code_state_only_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    left: dict[str, str],
    arrived: dict[str, str],
    removed: list[str],
) -> None:
    """On the real head read, the old name's row is the tombstone a move left. A row moved
    into the derived shadow with its text takes copies of the old name's links, so
    `memory.get` of it reads the state they had. A row that arrives in the target from the
    shadow, as a restore over a hidden move, a declassification or `namespace.restore`
    brings it, is linked anew from its text: the shadow row's code state would reach every
    reader of the target. So is a row of the shadow whose target row carries a removal
    entry, which a reader of the shadow row may not hold."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, tombstoned_at, source_trace, reach_removed, version) "
        f"VALUES ('o', '{left['namespace']}', 'a', 'u', '-', 'k', '{_MID}', '\"v\"', "
        f"'active', '2026-09-20 00:00:00', '{SUPERSEDED_TRACE}', {removed!r}, 2)"
    )
    linked: list[str] = []

    async def link_repository(org, cns, memories, existing, result):
        linked.extend(m["namespace"] for m in memories)
        await store.insert(
            [code_links._link_row(m, cns, "src/a.py", _QN, "h" * 40) for m in memories]
        )
        return [], [store.stored_at(m) for m in memories]

    monkeypatch.setattr(code_links, "_link_repository", link_repository)
    monkeypatch.setattr(code_links, "code_namespace_for", lambda org, ns, tags: _CNS)
    _code_reads(monkeypatch)
    await store.insert([store.link_row(_link(left, "changed", **_MARKED))])
    await code_links._link_org("o", [_head(arrived)], code_link_pass.PassResult(), rereads=0)
    if arrived == _KEPT and not removed:
        assert (linked, await _get_state(arrived)) == (
            [],
            {_MID: ("changed", "c" * 40, [("src/a.py", "changed")])},
        )
    else:
        assert (linked, await _get_state(arrived)) == (
            [arrived["namespace"]],
            {_MID: ("fresh", "", [("src/a.py", "fresh")])},
        )


@local_sql
@pytest.mark.asyncio
async def test_a_moved_row_written_again_after_its_delete_reads_its_copied_links(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shared row is moved to the derived shadow with its text, and the pass reads the
    moved row before the old name's tombstone: the head read finds that tombstone, and the
    moved row takes copies of the old name's links. Its delete tombstones the copies;
    written again with that text, it takes new copies, which the link table keeps over
    those tombstones, so `memory.get` of it reads the code state the links had."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, tombstoned_at, source_trace, version) "
        f"VALUES ('o', 'n', 'a', 'u', '-', 'k', '{_MID}', '\"v\"', 'active', "
        f"'2026-09-20 00:00:00', '{SUPERSEDED_TRACE}', 2)"
    )

    async def link_repository(*_: Any) -> Any:
        raise AssertionError("each write of the moved row holds the text its links were made from")

    monkeypatch.setattr(code_links, "_link_repository", link_repository)
    monkeypatch.setattr(code_links, "code_namespace_for", lambda org, ns, tags: _CNS)
    _code_reads(monkeypatch)
    await store.insert([store.link_row(_link(_SHARED, "changed", **_MARKED))])
    deleted = _head(_KEPT, tombstoned_at=datetime(2026, 9, 21))
    for head in (_head(_KEPT), deleted, _head(_KEPT)):
        await code_links._link_org("o", [head], code_link_pass.PassResult(), rereads=0)
    assert await _get_state(_KEPT) == {_MID: ("changed", "c" * 40, [("src/a.py", "changed")])}
    # the head read each pass took: the old name's row, deleted
    (old,) = await store.memory_heads("o", [_MID])
    assert (old["namespace"], old["tombstoned_at"] is not None) == ("n", True)
