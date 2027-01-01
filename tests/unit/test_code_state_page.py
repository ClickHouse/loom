"""The code state memory.list, memory.bulk_get and memory.get_by_id serve
(`server.memory.app.code_state`): one read of the code links for a page, the worst state
the caller may see, and a page that goes out without them when they cannot be read."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import server.memory.store as memory_repo
from server.auth import authz
from server.code.domain.index import remote
from server.core import ch, pg
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemoryListInput
from server.memory.api.models_procedure import ProcedureListInput
from server.memory.api.ops_crud import memory_get_by_id
from server.memory.app import (
    code_link_reads,
    code_state,
    handlers,
    private_notes,
    procedure,
    query,
    restore_marks,
)
from server.memory.domain import code_change
from server.memory.store import pg_memory
from server.memory.store.rows import MemoryRow, _hydrate
from server.observability import audit, degradations
from server.observability.budget_shape import (
    budget_shape_var,
    current_budget_shape,
    note_budget_shape,
)
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS

_WHO = {"org": "o", "namespace": "n", "agent": "a"}
_SHA = "a" * 64
_COMMIT = "c0ffee" * 6 + "c0ff"


def _mid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _columns(key: str, n: int, **over: Any) -> dict[str, Any]:
    """The stored columns of memory `n`, which names the repository `code-a` by its tag."""
    return {
        "memory_id": _mid(n),
        **_WHO,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": '"v"',
        "confidence": 1.0,
        "version": n,
        "created_at": "2026-09-19 00:00:00",
        # The score list's statement selects these, and its entries read them for `expired`.
        "expires_at": None,
        "on_expire": "",
        "tombstoned_at": None,
        # Selected too: an entry serves a copied row's class.
        "source_class": "asserted",
        "status": "active",
        "pinned": False,
        "run_id": "-",
        "source_trace": "",
        "tags": ["repo:a"],
        "entities": [],
        "files": ["src/a.py"],
        "content_sha256": _SHA,
        "evidence_count": 0,
        "recall_count": 0,
        "last_recalled_at": None,
        **over,
    }


def _row(key: str, n: int, **over: Any) -> MemoryRow:
    return _hydrate(_columns(key, n, **over))


def _link(n: int, state: str, *, key: str = "", **over: Any) -> dict[str, Any]:
    """A link made from memory `n` as `_columns` stores it, under `key` (`k<n>` unless
    given)."""
    return code_link_reads.store.LINK_COLS | {
        **_WHO,
        "memory_key": key or f"k{n}",
        "memory_id": _mid(n),
        "code_namespace": "code-a",
        "path": "src/a.py",
        "qualified_name": f"a::{state}",
        "state": state,
        "changed_since": _COMMIT if state in code_change.STALE else "",
        "inputs_hash": code_link_reads.inputs_hash(_SHA, ["src/a.py"], "code-a", "-"),
        **over,
    }


def _ids(states: dict[Any, code_state.CodeStateOut]) -> dict[str, code_state.CodeStateOut]:
    """`page_states`' answer by memory id, on a page of rows of distinct ids."""
    return {at[-1]: s for at, s in states.items()}


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The stored links (`rows`), the ids of each read of them (`reads`), how long a read
    takes (`takes_s`) and the repositories the caller may not read (`hidden`)."""
    seen = SimpleNamespace(rows=[], reads=[], takes_s=0.0, hidden=set())

    async def for_memories(org: str, ids: list[str]) -> list[dict[str, Any]]:
        seen.reads.append(ids)
        await asyncio.sleep(seen.takes_s)
        return [r for r in seen.rows if r["memory_id"] in ids]

    async def readable(org: str, namespaces: set[str]) -> set[str]:
        return namespaces - seen.hidden

    def trunk(org: str, namespace: str, tags: list[str]) -> str:
        return "code-a" if "repo:a" in tags else ""

    monkeypatch.setattr(code_state.store, "for_memories", for_memories)
    monkeypatch.setattr(code_state.code, "code_namespaces", lambda: ["code-a"])
    monkeypatch.setattr(code_state, "readable_namespaces", readable)
    monkeypatch.setattr(code_state, "code_namespace_for", trunk)
    token = budget_shape_var.set("")
    with degradations.scoped():
        yield seen
    budget_shape_var.reset(token)


# ---- the page read ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["repository", "tag", "row"])
async def test_a_page_with_nothing_to_link_reads_nothing(links, monkeypatch, missing: str) -> None:
    if missing == "repository":
        monkeypatch.setattr(code_state.code, "code_namespaces", lambda: [])
    rows = [] if missing == "row" else [_row("k", 1, tags=[] if missing == "tag" else ["repo:a"])]
    assert await code_state.page_states("o", rows) == {}
    assert (links.reads, current_budget_shape()) == ([], "")


@pytest.mark.asyncio
async def test_a_page_reads_its_links_once_and_each_memory_takes_its_worst_state(links) -> None:
    links.rows = [
        _link(1, "fresh"),
        _link(1, "changed"),
        _link(1, "moved"),
        _link(2, "moved"),
        _link(4, "pending", qualified_name="*"),
        _link(5, "missing", inputs_hash="made from its earlier text"),
    ]
    rows = [_row(f"k{n}", n, tags=["repo:a"] if n != 3 else []) for n in range(1, 6)]
    states = _ids(await code_state.page_states("o", rows))
    assert {mid: (s.code_state, s.changed_since) for mid, s in states.items()} == {
        _mid(1): ("changed", _COMMIT),
        _mid(2): ("moved", ""),
    }
    assert [a["state"] for a in states[_mid(1)].links] == ["changed", "fresh", "moved"]
    assert links.reads == [[_mid(1), _mid(2), _mid(4), _mid(5)]]  # memory 3 names no repository


@pytest.mark.asyncio
async def test_a_restored_memory_takes_only_its_own_code_links(links) -> None:
    # A restore preserves both the memory id and the inputs used to match a link.
    links.rows = [
        _link(1, "changed", key="one"),
        _link(2, "missing", key="two"),
        _link(2, "fresh", key="two", namespace="copy"),
    ]
    originals = [_row("one", 1), _row("two", 2)]
    copies = [_row("one", 1, namespace="copy"), _row("two", 2, namespace="copy")]
    source = _ids(await code_state.read_states("skill.evidence", "o", originals))
    restored = _ids(await code_state.read_states("skill.evidence", "o", copies))
    assert {mid: s.code_state for mid, s in source.items()} == {
        _mid(1): "changed",
        _mid(2): "missing",
    }
    assert {mid: s.code_state for mid, s in restored.items()} == {_mid(2): "fresh"}


@pytest.mark.asyncio
async def test_a_copy_restored_under_another_agent_takes_its_own_links_on_one_page(links) -> None:
    """The copy keeps the original's id and inputs in the same namespace: on one page,
    each row serves the links made from it, whatever order they are read in."""
    links.rows = [_link(1, "changed"), _link(1, "moved", agent="b")]
    rows = [_row("k1", 1), _row("k1", 1, agent="b")]
    for page in (rows, rows[::-1]):
        states = await code_state.page_states("o", page)
        served = [code_state.state_of(states, r) for r in rows]
        assert [(s.code_state, [a["agent"] for a in s.links]) for s in served if s] == [
            ("changed", ["a"]),
            ("moved", ["b"]),
        ]


@pytest.mark.asyncio
async def test_a_link_in_a_repository_the_caller_cannot_read_is_silent(links) -> None:
    secret = {"code_namespace": "code-secret"}
    links.hidden = {"code-secret"}
    links.rows = [
        _link(1, "fresh", key="both"),
        _link(1, "missing", key="both", **secret),
        _link(2, "changed", key="secret", **secret),
    ]
    states = _ids(await code_state.page_states("o", [_row("both", 1), _row("secret", 2)]))
    assert {mid: (s.code_state, s.changed_since) for mid, s in states.items()} == {
        _mid(1): ("fresh", "")
    }
    assert [a["code_namespace"] for a in states[_mid(1)].links] == ["code-a"]
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_a_read_that_fails_raises_links_unread(links, monkeypatch) -> None:
    async def refused(org: str, ids: list[str]) -> list[dict[str, Any]]:
        raise ConnectionError("refused")

    monkeypatch.setattr(code_state.store, "for_memories", refused)
    with pytest.raises(code_state.LinksUnread) as unread:
        await code_state.page_states("o", [_row("k1", 1)])
    assert isinstance(unread.value.__cause__, ConnectionError)


@pytest.mark.asyncio
async def test_a_bounded_read_waits_for_no_pool_slot(links, monkeypatch) -> None:
    monkeypatch.setattr(code_state, "pool_has_room", lambda slots: False)
    links.rows = [_link(1, "fresh")]
    with pytest.raises(code_state.LinksUnread):
        await code_state.page_states("o", [_row("k1", 1)])
    assert links.reads == []
    # memory.get's read has no bound and queues as the get's own reads do
    states = await code_state.page_states("o", [_row("k1", 1)], within_s=None)
    assert list(_ids(states)) == [_mid(1)]


@pytest.mark.asyncio
async def test_a_page_asks_for_each_of_its_repositories_once(links, monkeypatch) -> None:
    """Finding a row's repository asks every entry for its tag, on the event loop, and a
    page holds up to 1,000 rows."""
    names = ("a", "b", "c")
    owner = uuid4().hex  # no earlier test left these tags in the memo
    remotes = [f"https://github.com/{owner}/{x}.git" for x in names]
    entries = [
        {"org": "o", "namespace": f"code-{x}", "repo": f"{owner}/{x}", "git_remote": r}
        for x, r in zip(names, remotes, strict=True)
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    monkeypatch.setattr(code_state, "code_namespace_for", code_link_reads.code_namespace_for)
    tags = {x: remote.repo_tag(r) for x, r in zip(names, remotes, strict=True)}
    asked: list[list[str]] = []
    derived: list[str] = []

    def for_tags(org: str, of: list[str], _find: Any = code_state.code.namespace_for_tags) -> str:
        asked.append(of)
        return _find(org, of)

    def repo_tag(value: str, of: Any = remote.repo_tag) -> str:
        derived.append(value)
        return of(value)

    monkeypatch.setattr(code_state.code, "namespace_for_tags", for_tags)
    monkeypatch.setattr(remote, "repo_tag", repo_tag)
    repo_of = {n: "ac"[n % 2] for n in range(1, 51)}
    links.rows = [
        _link(
            n,
            "fresh",
            code_namespace=f"code-{x}",
            inputs_hash=code_link_reads.inputs_hash(_SHA, ["src/a.py"], f"code-{x}", "-"),
        )
        for n, x in repo_of.items()
    ]
    rows = [_row(f"k{n}", n, tags=[f"topic:{n}", tags[x]]) for n, x in repo_of.items()]
    states = _ids(await code_state.page_states("o", rows))
    assert sorted(states) == [_mid(n) for n in repo_of]
    assert sorted(asked) == sorted([[tags["a"]], [tags["c"]]])
    assert derived == remotes


# ---- the ops ---------------------------------------------------------------------------


@pytest.fixture
def stored(links, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The memories each op reads: a changed one, and one of no repository."""
    rows = [_columns("changed", 1), _columns("plain", 2, tags=[])]
    links.rows = [_link(1, "changed", key="changed"), _link(1, "fresh", key="changed")]

    async def hydrated(*_: Any, **__: Any) -> list[MemoryRow]:
        return [_hydrate(dict(r)) for r in rows]

    async def head(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(rows[0])

    async def same(rs: list[Any], **_: Any) -> list[Any]:
        return rs

    async def number(*_: Any, **__: Any) -> int:
        return 7

    async def nothing(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def namespaces(*_: Any, **__: Any) -> list[str]:
        return ["n"]

    async def allowed(*_: Any, **__: Any) -> bool:
        return True

    class _CH:
        async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return [dict(r) for r in rows] if "value_preview AS value" in sql else []

        async def query_one(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {"n": len(rows)}

    for name, stub in {
        "list_by_namespace": hydrated,
        "get_many_by_keys": hydrated,
        "overlay_usage_totals_many": same,
        "namespace_version": number,
        "count_by_namespace": number,
        "namespaces_of_id": namespaces,
    }.items():
        monkeypatch.setattr(memory_repo, name, stub)
    monkeypatch.setattr(query, "_canonical_keys_for_rows", nothing)
    monkeypatch.setattr(query, "shown_successors", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr(query, "get_client", _CH)
    monkeypatch.setattr(ch, "get_client", _CH)
    monkeypatch.setattr(authz, "row_reach", allowed)
    monkeypatch.setattr(audit, "emit_many", nothing)
    monkeypatch.setattr(pg_memory, "head_by_key", head)
    monkeypatch.setattr(pg_memory, "head_by_id", head)
    return rows


async def _listed(**over: Any) -> Any:
    return await query.handle_memory_list_op(MemoryListInput(**_WHO, **over))


async def _bulk(**over: Any) -> Any:
    keys = ["changed", "plain"]
    return await query.handle_memory_bulk_get(MemoryBulkGetInput(**_WHO, memory_keys=keys, **over))


async def _by_id() -> Any:
    return await handlers.handle_memory_get_by_id_op(MemoryGetByIdInput(org="o", memory_id=_mid(1)))


def _coded(entry: Any) -> dict[str, Any]:
    dumped = entry.model_dump(mode="json")
    return {k: dumped[k] for k in ("code_state", "changed_since") if k in dumped}


_CHANGED = {"code_state": "changed", "changed_since": _COMMIT}


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", ["recency", "score"])
@pytest.mark.parametrize("fields", [[], ["value"]], ids=["every_field", "projected"])
async def test_a_list_entry_carries_its_code_state(links, stored, sort_by, fields) -> None:
    out = await _listed(sort_by=sort_by, fields=fields)
    assert [_coded(e) for e in out.entries] == [_CHANGED, {}]
    assert links.reads == [[_mid(1)]]
    assert current_budget_shape() == "code_links"


@pytest.mark.asyncio
async def test_a_bulk_get_reads_links_for_the_fields_that_serve_them(links, stored) -> None:
    out = await _bulk()
    assert {k: _coded(r) for k, r in out.results.items()} == {"changed": _CHANGED, "plain": {}}
    assert [c.state for c in out.results["changed"].code] == ["changed", "fresh"]
    named = await _bulk(fields=["code_state"])
    assert _coded(named.results["changed"]) == {"code_state": "changed"}
    assert len(links.reads) == 2
    await _bulk(fields=["value"])
    assert len(links.reads) == 2


@pytest.mark.asyncio
async def test_a_listed_memory_takes_no_link_of_its_kept_version(
    links, stored, monkeypatch
) -> None:
    """A person's kept version in the derived shadow holds the listed row's id and its
    inputs: the list, the bulk read and the read by id serve the listed row's links alone,
    whether the kept version's links are stored beside them or not."""

    async def served() -> list[Any]:
        listed = (await _listed()).entries
        bulk = (await _bulk()).results["changed"]
        with monkeypatch.context() as m:
            m.setattr(pg, "enabled", lambda: True)  # the read by id goes to the authority
            by_id = await _by_id()
        return [
            *[_coded(e) for e in listed],
            _coded(bulk),
            [(c.path, c.state) for c in bulk.code],
            _coded(by_id),
        ]

    alone = await served()
    kept = {"namespace": "n~derived", "path": "src/b.py", "changed_since": "d" * 40}
    links.rows.append(_link(1, "missing", key="changed", **kept))
    beside = await served()
    assert alone == [
        _CHANGED,
        {},
        _CHANGED,
        [("src/a.py", "changed"), ("src/a.py", "fresh")],
        _CHANGED,
    ]
    assert beside == alone


@pytest.mark.asyncio
async def test_get_by_id_says_what_memory_get_says(links, stored, monkeypatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert _coded(await _by_id()) == _CHANGED
    assert current_budget_shape() == "code_links"
    note_budget_shape("")
    got = await handlers.handle_memory_get(MemoryGetInput(**_WHO, memory_key="changed"))
    assert _coded(got) == _CHANGED and [c.state for c in got.code] == ["changed", "fresh"]
    assert current_budget_shape() == ""  # its budget prices the links


@pytest.mark.asyncio
async def test_memory_get_alone_names_the_changed_code_the_linked_code_relies_on(
    links, stored, monkeypatch
) -> None:
    mark = {"path": "src/b.py", "name": "src.b::f", "commit": _COMMIT, "at": datetime(2026, 9, 20)}
    unseen = _link(
        1, "moved", key="changed", code_namespace="code-secret", deps_changed=[mark | {"name": "g"}]
    )
    links.hidden = {"code-secret"}
    links.rows = [_link(1, "fresh", key="changed", deps_changed=[mark], deps_more=2), unseen]
    others = [(await _bulk()).results["changed"], (await _listed()).entries[0]]
    monkeypatch.setattr(pg, "enabled", lambda: True)
    others.append(await _by_id())

    async def got(**over: Any) -> dict[str, Any]:
        out = await handlers.handle_memory_get(MemoryGetInput(**_WHO, memory_key="changed", **over))
        return out.model_dump(mode="json")

    relied = {
        "dependencies_changed": [
            {"path": "src/b.py", "symbol": "src.b::f", "changed_since": _COMMIT}
        ],
        "dependencies_changed_more": 2,
        "dependencies_note": "Code it relies on changed: `f` in `src/b.py`, commit c0ffeec; "
        "and 2 more. Read them before you rely on this note.",
    }
    whole = await got()
    assert {k: whole[k] for k in relied} == relied and whole["code_state"] == "fresh"
    assert await got(fields=["dependencies_note"]) == {
        "found": True,
        "unchanged": False,
        "source_class": "asserted",
        "dependencies_note": relied["dependencies_note"],
    }
    for entry in others:
        assert _coded(entry) == {"code_state": "fresh"}
        assert relied.keys().isdisjoint(entry.model_dump(mode="json"))
    reads = len(links.reads)
    await _bulk(fields=list(relied))
    assert len(links.reads) == reads  # it answers none of them
    links.rows.append(_link(1, "changed", key="changed"))
    whole = await got()
    assert _coded(await _by_id()) == _CHANGED and relied.keys().isdisjoint(whole)


@pytest.mark.asyncio
async def test_only_the_get_by_id_op_reads_links(links, stored, monkeypatch) -> None:
    """A correction and a removal request read a memory by the plain handler."""
    assert memory_get_by_id.handler.__wrapped__ is handlers.handle_memory_get_by_id_op  # type: ignore[attr-defined]
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=_mid(1)))
    assert out.found and _coded(out) == {}
    assert (links.reads, current_budget_shape()) == ([], "")


@pytest.mark.asyncio
async def test_a_poll_a_count_and_a_procedure_list_read_no_link(links, stored) -> None:
    polled = await _listed(known_version="7")
    assert polled.unchanged
    assert (await _listed(count_only=True)).total == 7
    await _listed(count_only=True, sort_by="score")
    stored[0]["memory_type"] = "procedural"
    listed = await procedure.handle_procedure_list(ProcedureListInput(**_WHO))
    assert len(listed.procedures) == 2
    assert links.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["memory.list", "score", "memory.bulk_get", "memory.get_by_id"])
async def test_a_stalled_link_read_is_cut_and_the_answer_goes_out_without_it(
    links, stored, monkeypatch, op: str
) -> None:
    """The page goes out whole but for its code state, which `degraded` names."""
    monkeypatch.setattr(pg, "enabled", lambda: op == "memory.get_by_id")
    links.takes_s = 60.0
    name = "memory.list" if op == "score" else op
    async with asyncio.timeout(5):  # far from the bound and from the stall
        if op == "memory.bulk_get":
            entries = list((await _bulk()).results.values())
        elif op == "memory.get_by_id":
            entries = [await _by_id()]
        else:
            sort_by = "score" if op == "score" else "recency"
            entries = (await _listed(sort_by=sort_by)).entries
    assert [_coded(e) for e in entries] == [{} for _ in entries] and entries
    assert degradations.current() == [f"{name}: code_links_dropped"]
    assert current_budget_shape() == code_state.SHAPE


@pytest.mark.parametrize("op", ["memory.list", "memory.bulk_get", "memory.get_by_id"])
def test_the_shape_prices_the_wait_on_top_of_what_it_follows(op: str) -> None:
    """The links are read after the op's other reads, at their largest shape. The caller's
    own private notes are read beside the page and noted after its links, so the "private"
    shape prices the links' wait on top of the base budget. A list of deleted rows reads
    the refusal policy for its marks after its links, so that shape prices its own wait
    on top of the links'."""
    # a page at another time ("past_time") reads no link
    not_followed = {code_state.SHAPE, "past_time", "private", restore_marks.SHAPE}
    shapes = OP_SHAPE_BUDGETS_P99_MS[op]
    followed = [OP_BUDGETS_P99_MS[op], *(shapes[s] for s in shapes.keys() - not_followed)]
    assert shapes[code_state.SHAPE] >= max(followed) + code_state.WITHIN_S * 1000
    if restore_marks.SHAPE in shapes:
        marks_ms = restore_marks.PROBE_WITHIN_S * 1000
        assert shapes[restore_marks.SHAPE] >= shapes[code_state.SHAPE] + marks_ms
    if "private" in shapes:
        assert shapes["private"] >= OP_BUDGETS_P99_MS[op] + code_state.WITHIN_S * 1000
        assert shapes["private"] >= private_notes.READ_S * 1000
