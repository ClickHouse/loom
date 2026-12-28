"""Erasing a user or namespace rewrites the code-link worker's cursors that name them."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.erasure.store import steps_memory as steps

_QUEUE = [17, 3, "o", "ns", "agent", "alice", "s1", "k"]
_BACKFILL = {"after": ["o", "ns", "agent", "alice", "s1", "k"]}
_SWEEP = {"after": ["o", "code", "a.py", "a::f", "ns", "1f3d0b0e-0000-0000-0000-000000000001"]}


def test_a_cursor_naming_an_erased_memory_loses_the_identity() -> None:
    assert json.loads(steps._scrubbed("queue", json.dumps(_QUEUE), "o", set(), "alice")) == [
        17,
        3,
        *[""] * 6,
    ]
    backfill = steps._scrubbed("backfill", json.dumps(_BACKFILL), "o", {"ns"}, "")
    assert json.loads(backfill or "") == {"after": ["o", "ns", "", "", "", ""]}
    sweep = steps._scrubbed("sweep", json.dumps(_SWEEP), "o", set(), "alice")
    assert json.loads(sweep or "")["after"][-1] == steps._NO_MEMORY
    seen = steps._scrubbed("seen/o/code", json.dumps(_SWEEP), "o", set(), "alice")
    assert json.loads(seen or "")["after"][-1] == steps._NO_MEMORY
    # another org, user or namespace: left as it was
    assert steps._scrubbed("queue", json.dumps(_QUEUE), "o", set(), "bob") is None
    assert steps._scrubbed("backfill", json.dumps(_BACKFILL), "p", {"ns"}, "") is None
    assert steps._scrubbed("recheck/o/code", '{"head": "c1"}', "o", {"ns"}, "") is None
    assert steps._scrubbed("queue", "[]", "o", set(), "alice") is None  # an empty queue


_EVENT_SWEEP = {"after": ["o", "ns", "1f3d0b0e-0000-0000-0000-000000000001", "code", "12"]}


def test_the_event_cursors_lose_the_identity_as_the_link_cursors_do() -> None:
    event = {"after": _BACKFILL["after"], "done": False, "cue_version": 1}
    scrubbed = steps._scrubbed("event_backfill", json.dumps(event), "o", set(), "alice")
    assert json.loads(scrubbed or "") == event | {"after": ["o", "ns", "", "", "", ""]}
    sweep = steps._scrubbed("event_sweep", json.dumps(_EVENT_SWEEP), "o", {"ns"}, "")
    assert json.loads(sweep or "")["after"] == ["o", "ns", steps._NO_MEMORY, "code", "12"]
    assert steps._scrubbed("event_backfill", json.dumps(event), "o", set(), "bob") is None
    assert steps._scrubbed("event_sweep", json.dumps(_EVENT_SWEEP), "p", {"ns"}, "") is None


def test_event_backfill_catch_up_is_scrubbed() -> None:
    """Once the scan is done its cursor has no `after`, and the queue position of its
    catch-up is scrubbed as the queue's."""
    event = {"done": True, "cue_version": 1, "catch_up": _QUEUE}
    scrubbed = steps._scrubbed("event_backfill", json.dumps(event), "o", set(), "alice")
    assert json.loads(scrubbed or "") == event | {"catch_up": [17, 3, *[""] * 6]}
    assert steps._scrubbed("event_backfill", json.dumps(event), "o", {"other"}, "") is None


class _CH:
    def __init__(self, queue: list[Any] = _QUEUE) -> None:
        self.queue = queue
        self.sql: list[tuple[str, dict[str, Any]]] = []
        self.inserted: list[dict[str, Any]] = []
        self.sequential: list[bool] = []  # whether each read ran under sequential_reads()

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append((sql, dict(params or {})))
        self.sequential.append(sequential_reads_active())
        if "code_index_state" in sql:
            return [{"state_key": "queue", "state_value": json.dumps(self.queue), "version": 9}]
        return []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.sql.append((sql, dict(params or {})))

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.extend(rows)


@pytest.mark.asyncio
async def test_the_scrub_writes_the_cursor_anew_and_deletes_what_it_was() -> None:
    ch = _CH()
    await steps._scrub_link_cursors("o", set(), "alice", ch)  # type: ignore[arg-type]
    (row,) = ch.inserted
    assert (row["state_key"], row["version"], json.loads(row["state_value"])[2:]) == (
        "queue",
        10,
        [""] * 6,
    )
    delete, params = ch.sql[-1]
    assert delete.startswith("DELETE FROM loom.code_index_state") and params["v"] == 10


@pytest.mark.asyncio
async def test_the_scrub_deletes_older_versions_when_the_current_one_names_someone_else() -> None:
    # FINAL reads bob's position; an older version not merged away yet may hold alice's
    ch = _CH([*_QUEUE[:5], "bob", *_QUEUE[6:]])
    await steps._scrub_link_cursors("o", set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.inserted == []
    delete, params = ch.sql[-1]
    assert delete.startswith("DELETE FROM loom.code_index_state")
    assert (params["key"], params["v"]) == ("queue", 9)
    read, params = ch.sql[0]
    assert params["keys"] == ["queue", "backfill", "sweep", "event_backfill", "event_sweep"]
    # the erasing org's checkpoints only: another org's cannot name the erased memory,
    # and each cursor read costs a synchronous delete
    assert "startsWith(state_key, {seen:String})" in read
    assert params["seen"] == f"{steps._SEEN_PREFIX}o/"
    # a stale read sees an older version, and the delete leaves the worker's newer one
    assert ch.sequential == [True]


class _RescanCH(_CH):
    """The cursors of `_CH` and, under Postgres, the org's rescan entries."""

    def __init__(self, entries: dict[str, Any]) -> None:
        super().__init__()
        self.entries = entries

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "{entries:String}" in sql:
            self.sql.append((sql, dict(params or {})))
            self.sequential.append(sequential_reads_active())
            return [
                {"state_key": k, "state_value": json.dumps(v), "version": 5}
                for k, v in self.entries.items()
            ]
        return await super().query_all(sql, params)


@pytest.mark.asyncio
@pytest.mark.parametrize(("namespaces", "user"), [({"ns"}, ""), (set(), "alice")])
async def test_under_postgres_a_rescan_entry_naming_an_erased_memory_reads_from_its_start(
    monkeypatch: pytest.MonkeyPatch, namespaces: set[str], user: str
) -> None:
    # Fails on main: nothing reads the rescan entries, whose `after` names a memory.
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    entries = {
        "rescan/o/": {"after": _BACKFILL["after"]},
        "rescan/o/other": {"after": ["o", "other", "agent", "bob", "s1", "k"]},
    }
    ch = _RescanCH(entries)
    await steps._scrub_link_cursors("o", namespaces, user, ch)  # type: ignore[arg-type]
    assert [(r["state_key"], r["state_value"], r["version"]) for r in ch.inserted[-1:]] == [
        ("rescan/o/", "{}", 6)
    ]
    read = next(params for sql, params in ch.sql if "{entries:String}" in sql)
    assert read["entries"] == "rescan/o/"  # the erasing org's entries only
    # both reads, the cursors' and the entries', are sequential: a stale one would keep an
    # older version, and the delete drop the worker's last write
    assert ch.sequential == [True, True]
    # every entry read drops its older versions, the one naming bob too, in one delete
    (params,) = [p for sql, p in ch.sql if sql.startswith("DELETE") and "current" in p]
    assert params["keys"] == ["rescan/o/", "rescan/o/other"]
    assert params["current"] == [("rescan/o/", 6), ("rescan/o/other", 5)]


@pytest.mark.asyncio
async def test_under_postgres_thousands_of_rescan_entries_cost_one_insert_and_few_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    entries: dict[str, Any] = {f"rescan/o/n{i:04}": {} for i in range(5000)}
    entries["rescan/o/n0007"] = {"after": ["o", "n0007", "agent", "alice", "s1", "k"]}
    ch = _RescanCH(entries)
    await steps._scrub_link_cursors("o", set(), "alice", ch)  # type: ignore[arg-type]
    assert [r["state_key"] for r in ch.inserted] == ["queue", "rescan/o/n0007"]
    deletes = [p for sql, p in ch.sql if sql.startswith("DELETE") and "current" in p]
    assert 1 < len(deletes) <= 10  # one a parameter's worth of entries
    assert sum(len(p["keys"]) for p in deletes) == 5000
    assert ("rescan/o/n0007", 6) in [c for p in deletes for c in p["current"]]


@pytest.mark.asyncio
async def test_clickhouse_only_scrubs_no_rescan_entry() -> None:
    ch = _RescanCH({"rescan/o/": {"after": _BACKFILL["after"]}})
    await steps._scrub_link_cursors("o", {"ns"}, "", ch)  # type: ignore[arg-type]
    assert not any("{entries:String}" in sql for sql, _ in ch.sql)


@pytest.mark.asyncio
async def test_under_postgres_a_namespace_erasure_deletes_its_cursor_and_rescan_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = _RescanCH({})

    async def counted(*args: Any, **kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(steps, "count_then_mutate", counted)
    await steps.delete_code_links_by_namespace("o", ["ns", "ns2"], ch=ch)  # type: ignore[arg-type]
    (delete, params), *_ = [(s, p) for s, p in ch.sql if "state_key IN" in s and "DELETE" in s]
    assert params["keys"] == ["rescan/o/ns", "rescan/o/ns2", "seq/o/ns", "seq/o/ns2"]
    assert "lightweight_deletes_sync = 2" in delete


class _StateCH(_CH):
    """The state rows `stored` (key -> value), each at version 5. A read answers the rows
    its own parameters reach: a key it names, or one under the prefix it binds."""

    def __init__(self, stored: dict[str, Any]) -> None:
        super().__init__()
        self.stored = stored

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append((sql, dict(params or {})))
        self.sequential.append(sequential_reads_active())
        named = set(params.get("keys", ()))
        prefix = params["entries"] if "{entries:String}" in sql else params["seen"]
        return [
            {"state_key": k, "state_value": json.dumps(v), "version": 5}
            for k, v in self.stored.items()
            if k in named or k.startswith(prefix)
        ]

    def rewritten(self) -> list[tuple[str, int]]:
        """(key, version) of each row inserted, in key order."""
        return sorted((r["state_key"], r["version"]) for r in self.inserted)

    def kept(self) -> list[tuple[str, int]]:
        """(key, version) of each row a delete of older versions keeps, in key order."""
        deletes = [p for sql, p in self.sql if sql.startswith("DELETE")]
        one = [(p["key"], p["v"]) for p in deletes if "key" in p]
        return sorted(one + [tuple(c) for p in deletes for c in p.get("current", ())])


def _link(org: str, code_namespace: str = "code") -> dict[str, Any]:
    """A checkpoint's value: the key of a link of `org`."""
    return {"after": [org, code_namespace, *_SWEEP["after"][2:]]}


def _entry(org: str, namespace: str = "n") -> dict[str, Any]:
    """A rescan entry's value: the identity of a memory alice wrote in `org`."""
    return {"after": [org, namespace, "agent", "alice", "s1", "k"]}


# An org whose name holds `/` or `%`, and its name as `state_keys.key_part` writes it. The
# last is also the written form of the first.
_WRITTEN = [("a/b", "a%2Fb"), ("50%", "50%25"), ("a%2Fb", "a%252Fb")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("org", "written"), _WRITTEN)
async def test_a_checkpoint_under_either_spelling_of_the_org_loses_the_erased_memory(
    org: str, written: str
) -> None:
    """Fails when the scrub reads the checkpoints under one spelling of the org alone: a
    build that writes names as they are keeps a checkpoint under `seen/<name>/`, and
    `state_keys.scope_key` writes it under the name's written form."""
    keys = [f"seen/{org}/code", f"seen/{written}/code"]
    ch = _StateCH({k: _link(org) for k in keys})
    await steps._scrub_link_cursors(org, set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.rewritten() == sorted((k, 6) for k in keys)
    scrubbed = {"after": [*_link(org)["after"][:-1], steps._NO_MEMORY]}
    assert [json.loads(r["state_value"]) for r in ch.inserted] == [scrubbed, scrubbed]
    assert ch.kept() == sorted((k, 6) for k in keys)
    assert all(ch.sequential)


@pytest.mark.asyncio
async def test_a_cursor_read_by_name_under_both_spellings_is_rewritten_once() -> None:
    """Fails when the scrub handles a row once for each read that returns it: `sweep` is
    read by name, so the read under each spelling of the org returns it, and the scrub
    writes one new version of it and sends one delete of its older ones."""
    ch = _StateCH({"sweep": _link("a/b")})
    await steps._scrub_link_cursors("a/b", set(), "alice", ch)  # type: ignore[arg-type]
    assert [params["seen"] for sql, params in ch.sql if sql.startswith("SELECT")] == [
        "seen/a%2Fb/",
        "seen/a/b/",
    ]
    assert ch.rewritten() == ch.kept() == [("sweep", 6)]


@pytest.mark.asyncio
async def test_a_checkpoint_of_another_org_under_the_erased_orgs_name_is_left() -> None:
    """`seen/a/b/c` is the checkpoint of (`a`, `b/c`), and it starts with the name of org
    `a/b`: an erasure in `a/b` reads it and leaves the link of `a` it holds."""
    ch = _StateCH({"seen/a/b/c": _link("a", "b/c")})
    await steps._scrub_link_cursors("a/b", set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.inserted == []
    assert ch.kept() == [("seen/a/b/c", 5)]


@pytest.mark.asyncio
async def test_an_org_named_as_anothers_written_form_keeps_the_other_orgs_checkpoint() -> None:
    """`seen/a%2Fb/c` is the checkpoint of (`a/b`, `c`), and it starts with the name of org
    `a%2Fb`, whose own is `seen/a%252Fb/c`. Each erasure rewrites the checkpoint that
    holds a link of its org; the one in `a/b` does not read the other org's."""
    stored = {"seen/a%2Fb/c": _link("a/b", "c"), "seen/a%252Fb/c": _link("a%2Fb", "c")}
    ch = _StateCH(stored)
    await steps._scrub_link_cursors("a%2Fb", set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.rewritten() == [("seen/a%252Fb/c", 6)]
    assert ch.kept() == [("seen/a%252Fb/c", 6), ("seen/a%2Fb/c", 5)]
    ch = _StateCH(stored)
    await steps._scrub_link_cursors("a/b", set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.rewritten() == ch.kept() == [("seen/a%2Fb/c", 6)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("org", "written"), _WRITTEN)
async def test_a_rescan_entry_under_either_spelling_of_the_org_reads_from_its_start(
    org: str, written: str
) -> None:
    """Fails when the scrub reads the rescan entries under one spelling of the org alone:
    the entry a build that writes names as they are left names the erased memory too."""
    keys = [f"rescan/{org}/n", f"rescan/{written}/n"]
    ch = _StateCH({k: _entry(org) for k in keys})
    await steps._scrub_rescan_entries(org, set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.rewritten() == sorted((k, 6) for k in keys)
    assert {r["state_value"] for r in ch.inserted} == {"{}"}
    # the one delete of older versions covers the entries of both spellings
    (delete,) = [p for sql, p in ch.sql if sql.startswith("DELETE")]
    assert delete["keys"] == sorted(keys)
    assert ch.kept() == sorted((k, 6) for k in keys)
    assert all(ch.sequential)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "key", "entry"),
    [
        # the entry of (`a`, `b/n`) starts with the name of org `a/b`
        ("a/b", "rescan/a/b/n", _entry("a", "b/n")),
        # the entry of (`a/b`, `n`) starts with the name of org `a%2Fb`
        ("a%2Fb", "rescan/a%2Fb/n", _entry("a/b")),
    ],
)
async def test_a_rescan_entry_of_another_org_under_the_erased_orgs_name_is_left(
    org: str, key: str, entry: dict[str, Any]
) -> None:
    """An entry is rewritten when the identity it holds is of the erased org, whichever
    key it is under: one of another org is read and keeps its `after`."""
    ch = _StateCH({key: entry})
    await steps._scrub_rescan_entries(org, set(), "alice", ch)  # type: ignore[arg-type]
    assert ch.inserted == []
    assert ch.kept() == [(key, 5)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "keys"),
    [
        # `50%` is no org's written form, so `seq/50%/n` names no scope: only a build that
        # writes names as they are wrote it, for this namespace
        ("50%", ["rescan/50%/n", "rescan/50%25/n", "seq/50%/n", "seq/50%25/n"]),
        ("50%/x", ["rescan/50%/x/n", "rescan/50%25%2Fx/n", "seq/50%/x/n", "seq/50%25%2Fx/n"]),
        ("a%2fb", ["rescan/a%252fb/n", "rescan/a%2fb/n", "seq/a%252fb/n", "seq/a%2fb/n"]),
        # `seq/a/b/n` is the cursor of (`a`, `b/n`)
        ("a/b", ["rescan/a%2Fb/n", "seq/a%2Fb/n"]),
        # `seq/a%2Fb/n` is the cursor of (`a/b`, `n`)
        ("a%2Fb", ["rescan/a%252Fb/n", "seq/a%252Fb/n"]),
    ],
)
async def test_a_namespace_erasure_deletes_the_namespaces_keys_and_no_other_scopes(
    org: str, keys: list[str]
) -> None:
    """Fails when a namespace erasure leaves the key a build that writes names as they are
    gave the namespace, where that key names no scope, or deletes one that names another
    scope: that scope's cursor would restart, and the rescan it is owed be lost."""
    ch = _StateCH({})
    await steps._delete_namespace_cursors(org, {"n"}, ch)  # type: ignore[arg-type]
    ((delete, params),) = ch.sql
    assert delete.startswith("DELETE FROM loom.code_index_state")
    assert params == {"ns": "memory_code_links", "keys": keys}


@pytest.mark.asyncio
async def test_a_plain_orgs_statements_bind_its_name_once() -> None:
    """An org whose name holds neither `/` nor `%` has one spelling: each step sends one
    statement, with the org's name as it is."""
    ch = _StateCH({})
    await steps._scrub_link_cursors("o", {"ns"}, "", ch)  # type: ignore[arg-type]
    await steps._scrub_rescan_entries("o", {"ns"}, "", ch)  # type: ignore[arg-type]
    await steps._delete_namespace_cursors("o", {"ns", "ns2"}, ch)  # type: ignore[arg-type]
    assert [params for _, params in ch.sql] == [
        {"ns": "memory_code_links", "keys": list(steps._LINK_CURSOR_KEYS), "seen": "seen/o/"},
        {"ns": "memory_code_links", "entries": "rescan/o/"},
        {
            "ns": "memory_code_links",
            "keys": ["rescan/o/ns", "rescan/o/ns2", "seq/o/ns", "seq/o/ns2"],
        },
    ]
    assert [sql.split()[0] for sql, _ in ch.sql] == ["SELECT", "SELECT", "DELETE"]
