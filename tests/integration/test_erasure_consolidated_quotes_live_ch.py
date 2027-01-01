"""A user erasure retires the consolidated summaries built from the user's memories,
though they live under another identity, and deletes the cached `memory.ask` answers
and the precedents that quoted them, deleting every row; the residue census counts
the same rows. A summary of a key in a namespace where the user holds none stays, and
so do the answers that quoted it. In-process against a live ClickHouse; skips without
LOOM_CH_HOST. A `namespace` erasure sent to the server deletes the precedents asked in
the namespace and those whose window names a memory row of it, and moves the org's
write mark. A `user_id` erasure sent to the server deletes the cached answers and the
precedents that list a record of the user under the record's own key, and the org's
cached responses that list no key. A row step of a `user_id` erasure stamps its rows
before it reads their keys. A statement a step sends again is a command of its own in
`system.mutations`."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.core.ch_names import split_table
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.predicates import UID, USER_HIT_KEYS
from server.memory.store.rows import build_embedding_row
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

_MEMORY_COLS = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
_MEMORY_COLS += ["memory_type", "value", "version", "tags"]
_COUNTED = ("loom.memory", "loom.llm_response_cache", "loom.memory_ask_precedents")
# The user saga's steps this covers, in saga order.
_STEPS = (
    ("memory.tombstone", memory_steps.tombstone_memory_by_user),
    ("consolidated.tombstone", graph_steps.tombstone_consolidated_dependents_by_user),
    ("llm_response_cache.delete", graph_steps.delete_llm_response_cache_by_user),
    ("ask_precedents.delete", graph_steps.delete_ask_precedents_by_user),
    ("memory.retire", graph_steps.retire_memory_by_user),
)
# Two records of the schema `plans` with no memory key: the first user's and another's.
_SCHEMA_ID = "33333333-3333-4333-8333-333333333333"
_RECORD_IDS = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")


async def _run(name: str, step: Any, org: str, ch: Any) -> int:
    with erasure_mutations.step_scope(name):
        return int(await step(org, "alice", ch=ch))


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _seed(ch_client: Any, org: str) -> None:
    def memory(ns: str, user_id: str, key: str, value: str, tags: list[str], v: int = 1) -> None:
        ch_client.insert(
            "loom.memory",
            [[org, ns, "a", user_id, "-", key, "fact", value, v, tags]],
            column_names=_MEMORY_COLS,
        )

    memory("ns", "alice", "user_diet", "alice is vegetarian", [])
    memory("ns", "bob", "bob-diet", "bob eats fish", [])
    # the same extractor key, another user's fact, in another namespace
    memory("ns2", "carol", "user_diet", "carol is vegan", [])
    # summaries written under '-': one folded alice's row, the others did not
    consolidated = ["consolidated", "src:user_diet", "src:bob-diet"]
    memory("ns", "-", "topic-diets", "alice is vegetarian; bob eats fish", consolidated)
    memory("ns", "-", "topic-bob", "bob eats fish", ["consolidated", "src:bob-diet"])
    # rebuilt under the same key from bob's fact alone: the newer version stays
    memory("ns", "-", "topic-rebuilt", "alice is vegetarian", ["consolidated", "src:user_diet"])
    memory("ns", "-", "topic-rebuilt", "bob eats fish", ["consolidated", "src:bob-diet"], v=2)
    memory("ns2", "-", "topic-carol", "carol is vegan", ["consolidated", "src:user_diet"])
    # a summary of alice's fact whose row has merged away: only its history names her
    ch_client.insert(
        "loom.memory_versions",
        [[org, "ns", "a", "-", "-", "topic-gone", "fact", "alice is vegetarian", 1, consolidated]],
        column_names=_MEMORY_COLS,
    )
    # a summary tagged with alice's key in a namespace she holds no key in: not hers
    memory("ns3", "-", "topic-cross", "alice is vegetarian", ["consolidated", "src:user_diet"])
    vector = build_embedding_row(
        org=org,
        namespace="ns",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="topic-diets",
        content_excerpt="alice is vegetarian",
        tags=consolidated,
        embedding=[0.0] * 3072,
        memory_key_embedding=[0.0] * 3072,
        embedding_dim=3072,
        version=1,
    )
    ch_client.insert("loom.memory_embeddings", [list(vector.values())], column_names=list(vector))
    ch_client.insert(
        "loom.llm_response_cache",
        [
            ["m", "quoted-topic", org, "ns", "ask_synthesize", "vegetarian", ["topic-diets"]],
            ["m", "quoted-bob", org, "ns", "ask_synthesize", "fish", ["topic-bob"]],
            ["m", "quoted-carol", org, "ns2", "ask_synthesize", "vegan", ["topic-carol"]],
            ["m", "quoted-gone", org, "ns", "ask_synthesize", "vegetarian", ["topic-gone"]],
        ],
        column_names=["model", "key", "org", "namespace", "stage", "text", "window_keys"],
    )
    ch_client.insert(
        "loom.memory_ask_precedents",
        [
            [org, "ns", "a" * 64, "diets?", "vegetarian", ["topic-diets"], []],
            [org, "ns", "b" * 64, "bob?", "fish", [], ["topic-bob"]],
            [org, "ns2", "c" * 64, "carol?", "vegan", ["topic-carol"], []],
            [org, "ns", "d" * 64, "gone?", "vegetarian", [], ["topic-gone"]],
        ],
        column_names=["org", "namespace", "precedent_key", "question", "answer"]
        + ["cited_keys", "window_keys"],
    )


def _column(ch_client: Any, org: str, sql: str) -> list[str]:
    rows = ch_client.query(sql, parameters={"org": org}).result_rows
    return sorted(str(r[0]) for r in rows)


@pytest.mark.parametrize("crash", [False, True])
async def test_the_answers_that_quoted_a_consolidated_row_leave_with_its_source(
    ch_client, ch, monkeypatch: pytest.MonkeyPatch, crash: bool
) -> None:
    """`crash`: `memory.retire` stops after the summaries' delete, before the user's,
    and runs again, as a resumed saga does."""
    org = unique_org("erconsol")
    _seed(ch_client, org)
    caches = _COUNTED[1:]
    if crash:
        real = graph_steps.delete_scoped
        stopped: list[str] = []

        async def stop_once(table: str, **kw: Any) -> int:
            if table == "loom.memory" and kw["scope_where"] == UID and not stopped:
                stopped.append(table)
                raise RuntimeError("stopped")
            return await real(table, **kw)

        monkeypatch.setattr(graph_steps, "delete_scoped", stop_once)
    with erasure_mutations.saga_scope(f"erasure-{org}"):
        # her row and the live summary of it; the census counts every version, so the
        # rebuilt summary's first too while no merge has dropped it (read on both sides of
        # the census, as a merge can land between)
        unmerged = "SELECT count() FROM loom.memory WHERE org = {org:String} "
        unmerged += "AND memory_key = 'topic-rebuilt' AND has(tags, 'src:user_diet')"
        first = ch_client.query(unmerged, parameters={"org": org}).result_rows[0][0]
        before = await erasure_census.residue_census(
            org, "user_id", "alice", ch=ch, contact_keys=[], spellings=["alice"]
        )
        last = ch_client.query(unmerged, parameters={"org": org}).result_rows[0][0]
        assert before["loom.memory"] - 2 in {first, last}
        assert {t: before[t] for t in caches} == {
            "loom.llm_response_cache": 2,
            "loom.memory_ask_precedents": 2,
        }
        for name, step in _STEPS[:-1]:
            await _run(name, step, org, ch)
        # counted while the user's keys still name the rows: the census reads none
        mid = await erasure_census.residue_census(
            org, "user_id", "alice", ch=ch, contact_keys=[], spellings=["alice"]
        )
        assert {t: mid[t] for t in caches} == dict.fromkeys(caches, 0)
        # an answer cached after the cache steps that quotes a summary they retired
        ch_client.insert(
            "loom.llm_response_cache",
            [["m", "quoted-late", org, "ns", "ask_synthesize", "vegetarian", ["topic-diets"]]],
            column_names=["model", "key", "org", "namespace", "stage", "text", "window_keys"],
        )
        # a row of alice's written live since memory.tombstone
        ch_client.insert(
            "loom.memory",
            [[org, "ns", "a", "alice", "-", "user_late", "fact", "alice is late", 1, []]],
            column_names=_MEMORY_COLS,
        )
        if crash:
            with pytest.raises(RuntimeError):
                await _run(*_STEPS[-1], org, ch)
        await _run(*_STEPS[-1], org, ch)
        assert not crash or stopped == ["loom.memory"]
        after = await erasure_census.residue_census(
            org, "user_id", "alice", ch=ch, contact_keys=[], spellings=["alice"]
        )
    assert after["loom.memory"] == 0

    memory = "SELECT memory_key FROM loom.memory FINAL WHERE org = {org:String}"
    live = _column(ch_client, org, f"{memory} AND tombstoned_at IS NULL")
    assert live == [
        "bob-diet",
        "topic-bob",
        "topic-carol",
        "topic-cross",
        "topic-rebuilt",
        "user_diet",
    ]
    # none of alice's rows or of the summaries' is left, not even a tombstone
    kept = _column(ch_client, org, f"{memory} AND user_id IN ('alice', '-')")
    assert kept == ["topic-bob", "topic-carol", "topic-cross", "topic-rebuilt"]
    # every version, merged or not: the rebuilt summary keeps only its new one
    rebuilt = (
        "SELECT value FROM loom.memory WHERE org = {org:String} AND memory_key = 'topic-rebuilt'"
    )
    assert _column(ch_client, org, rebuilt) == ["bob eats fish"]
    vectors = "SELECT memory_key FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
    assert _column(ch_client, org, vectors) == []
    cache = "SELECT key FROM loom.llm_response_cache WHERE org = {org:String}"
    assert _column(ch_client, org, cache) == ["quoted-bob", "quoted-carol"]
    prec = "SELECT question FROM loom.memory_ask_precedents WHERE org = {org:String}"
    assert _column(ch_client, org, prec) == ["bob?", "carol?"]


async def test_a_user_erasure_deletes_the_event_refs_of_her_memories_and_their_summaries(
    ch_client, ch
) -> None:
    """Her memory's refs go with the user scope, and a summary's of her memory with the
    summaries; another user's and a summary not built from her memories stay."""
    org = unique_org("erconsol")
    _seed(ch_client, org)
    heads = ch_client.query(
        "SELECT memory_key, toString(memory_id), user_id FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = 'ns'",
        parameters={"org": org},
    ).result_rows
    named = ("user_diet", "topic-diets", "bob-diet", "topic-bob")
    ch_client.insert(
        "loom.memory_event_refs",
        [
            [org, "ns", mid, "code-widgets", "12", user, key, "waiting", 1, "h", 1]
            for key, mid, user in heads
            if key in named
        ],
        column_names=["org", "namespace", "memory_id", "code_namespace", "ref", "user_id"]
        + ["memory_key", "cue", "cue_version", "inputs_hash", "version"],
    )
    refs = "SELECT memory_key FROM loom.memory_event_refs WHERE org = {org:String}"
    assert _column(ch_client, org, refs) == sorted(named)
    steps = (
        ("memory.tombstone", memory_steps.tombstone_memory_by_user),
        ("consolidated.tombstone", graph_steps.tombstone_consolidated_dependents_by_user),
        ("code_links.delete", memory_steps.delete_code_links_by_user),
    )
    with erasure_mutations.saga_scope(f"erasure-{org}"):
        for name, step in steps:
            await _run(name, step, org, ch)
        after = await erasure_census.residue_census(
            org, "user_id", "alice", ch=ch, contact_keys=[], spellings=["alice"]
        )
    assert after["loom.memory_event_refs"] == 0
    assert _column(ch_client, org, refs) == ["bob-diet", "topic-bob"]


async def test_a_namespace_erasure_deletes_the_precedents_that_name_a_memory_row_of_the_namespace(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """`erasure.request` for the namespace `b`, sent to the server: the delete is a
    mutation over an array column, with the settings the table takes. Fails when a
    precedent asked in `a` whose window names a memory row of `b` stays, when one whose
    window names only `a` is deleted, or when the saga moves no org-wide `erasure` mark."""
    org = unique_org("erwindow")
    ch_client.insert(
        "loom.memory_ask_precedents",
        [
            [org, "b", "a" * 64, "asked in b", "x", ["b"]],
            [org, "a", "b" * 64, "asked in a of a and b", "x", ["a", "b"]],
            [org, "a", "c" * 64, "asked in a of a", "x", ["a"]],
        ],
        column_names=["org", "namespace", "precedent_key", "question", "answer"]
        + ["window_namespaces"],
    )
    prec = "SELECT question FROM loom.memory_ask_precedents WHERE org = {org:String}"
    assert len(_column(ch_client, org, prec)) == 3
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    body = {"org": org, "scope_type": "namespace", "scope_value": "b", "requester": "ops@loom.test"}
    receipts: list[dict[str, Any]] = []
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        for _ in range(3):  # sent again while a step left rows
            r = await past_rate_limit(
                lambda: client.post(
                    "/v1/erasure.request", json=body, headers={"Authorization": f"Bearer {admin}"}
                )
            )
            assert r.status_code == 200, r.text[:400]
            receipts.append(r.json())
            if receipts[-1]["status"] == "completed":
                break
    assert receipts[-1]["status"] == "completed", receipts[-1]
    assert _column(ch_client, org, prec) == ["asked in a of a"]
    marks = ch_client.query(
        "SELECT count() FROM loom.namespace_write_marks FINAL WHERE org = {org:String} "
        "AND namespace = '*' AND plane = 'erasure' "
        "AND last_write > parseDateTime64BestEffort({at:String}, 3, 'UTC')",
        parameters={"org": org, "at": receipts[0]["requested_at"]},
    ).result_rows
    assert marks == [(1,)]


async def test_a_user_erasure_deletes_the_cached_answers_and_precedents_that_list_a_record_it_deletes(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """`erasure.request` for the user `u1`, sent to the server: the saga's own step reads
    the keys of the user's records, deletes the answers that list one with two mutations
    over an array column, and deletes the records. Fails when a cached answer or a
    precedent that lists only a record of `u1` under the record's own key stays, or when
    a record of `u2` or an answer that lists it is deleted."""
    org = unique_org("erlisted")
    mine, theirs = _RECORD_IDS
    ch_client.insert(
        "loom.memory_records",
        [
            [mine, org, "a", _SCHEMA_ID, "plans", "u1"],
            [theirs, org, "a", _SCHEMA_ID, "plans", "u2"],
        ],
        column_names=["record_id", "org", "namespace", "schema_id", "schema_name", "user_id"],
    )
    ch_client.insert(
        "loom.llm_response_cache",
        [
            ["m", f"{org}-u1", org, "a", "ask_synthesize", "x", [f"record:plans:{mine}"]],
            ["m", f"{org}-u2", org, "a", "ask_synthesize", "x", [f"record:plans:{theirs}"]],
        ],
        column_names=["model", "key", "org", "namespace", "stage", "text", "window_keys"],
    )
    ch_client.insert(
        "loom.memory_ask_precedents",
        [
            [org, "a", "a" * 64, "of u1", "x", [f"record:plans:{mine}"]],
            [org, "a", "b" * 64, "of u2", "x", [f"record:plans:{theirs}"]],
        ],
        column_names=["org", "namespace", "precedent_key", "question", "answer", "window_keys"],
    )
    records = "SELECT user_id FROM loom.memory_records WHERE org = {org:String}"
    cache = "SELECT key FROM loom.llm_response_cache WHERE org = {org:String}"
    prec = "SELECT question FROM loom.memory_ask_precedents WHERE org = {org:String}"
    assert _column(ch_client, org, records) == ["u1", "u2"]
    assert _column(ch_client, org, cache) == [f"{org}-u1", f"{org}-u2"]
    assert _column(ch_client, org, prec) == ["of u1", "of u2"]
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    body = {"org": org, "scope_type": "user_id", "scope_value": "u1", "requester": "ops@loom.test"}
    receipt: dict[str, Any] = {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        for _ in range(3):  # sent again while a step left rows
            r = await past_rate_limit(
                lambda: client.post(
                    "/v1/erasure.request", json=body, headers={"Authorization": f"Bearer {admin}"}
                )
            )
            assert r.status_code == 200, r.text[:400]
            receipt = r.json()
            if receipt["status"] == "completed":
                break
    assert receipt["status"] == "completed", receipt
    assert _column(ch_client, org, records) == ["u2"]
    assert _column(ch_client, org, cache) == [f"{org}-u2"]
    assert _column(ch_client, org, prec) == ["of u2"]


def _served(ch_client: Any, org: str, name: str, user_id: str) -> list[str]:
    """The keys of the rows of `user_id` a leg of `memory.ask` reads in the first table
    of the step `name`: the newest version of each row, unless it is stamped."""
    table, key, _ = USER_HIT_KEYS[name][0]
    live = f"SELECT {key} FROM {table} FINAL WHERE org = {{org:String}} AND tombstoned_at IS NULL"
    return _column(ch_client, org, f"{live} AND user_id = '{user_id}'")


@pytest.mark.parametrize(
    "name, step, bare",
    [
        # its rows go with a lightweight delete
        (
            "memory_chunks.tombstone",
            graph_steps.delete_memory_chunks_and_answers_by_user,
            "delete_memory_chunks_by_user",
        ),
        # its rows go with an `ALTER … DELETE`
        (
            "records.tombstone",
            graph_steps.delete_records_and_answers_by_user,
            "delete_records_by_user",
        ),
    ],
    ids=["chunks", "records"],
)
async def test_a_row_step_ended_after_its_rows_delete_and_run_again_leaves_no_answer_that_lists_a_row(
    ch_client, ch, monkeypatch: pytest.MonkeyPatch, name: str, step: Any, bare: str
) -> None:
    """The step on the live tables, each mutation awaited by its state, ended behind its
    rows delete and run again. Between the first delete of the answers and the rows
    delete a leg's read of alice's rows runs, and a cached answer and a precedent are
    stored that list each key it finds. Fails when the two answer tables then hold more
    than bob's pair, when a row of alice is left, or when a row of bob is stamped or
    deleted."""
    org = unique_org("erstamp")
    mine, theirs = _RECORD_IDS
    ch_client.insert(
        "loom.memory_chunks",
        [
            [org, "a", "ci", user, session, 3, "x", digit * 64, [0.0] * 3072]
            for user, session, digit in (("alice", "s1", "1"), ("bob", "s2", "2"))
        ],
        column_names=["org", "namespace", "agent", "user_id", "session_id", "chunk_index"]
        + ["content", "content_sha256", "embedding"],
    )
    ch_client.insert(
        "loom.memory_records",
        [
            [mine, org, "a", _SCHEMA_ID, "plans", "alice"],
            [theirs, org, "a", _SCHEMA_ID, "plans", "bob"],
        ],
        column_names=["record_id", "org", "namespace", "schema_id", "schema_name", "user_id"],
    )
    listed = {user: _served(ch_client, org, name, user) for user in ("alice", "bob")}
    assert all(len(keys) == 1 for keys in listed.values()), listed
    cache_cols = ["model", "key", "org", "namespace", "stage", "text", "window_keys"]
    prec_cols = ["org", "namespace", "precedent_key", "question", "answer", "window_keys"]

    def store(marker: str, keys: list[str]) -> None:
        """A cached answer and a precedent that list `keys`."""
        ch_client.insert(
            "loom.llm_response_cache",
            [["m", f"{org}-{marker}", org, "a", "ask_synthesize", "x", keys]],
            column_names=cache_cols,
        )
        ch_client.insert(
            "loom.memory_ask_precedents",
            [[org, "a", marker[0] * 64, f"of {marker}", "x", keys]],
            column_names=prec_cols,
        )

    for user, keys in listed.items():
        store(user, keys)
    rows = getattr(graph_steps, bare)

    async def read_then_deleted(org_: str, user_id: str, *, ch: Any) -> int:
        if found := _served(ch_client, org_, name, user_id):
            store("late", found)
        await rows(org_, user_id, ch=ch)
        raise RuntimeError("ended")

    with erasure_mutations.saga_scope(f"erasure-{org}"):
        with monkeypatch.context() as replaced:
            replaced.setattr(graph_steps, bare, read_then_deleted)
            with pytest.raises(RuntimeError, match="ended"):
                await _run(name, step, org, ch)
        assert await _run(name, step, org, ch) == 0
    cache = "SELECT key FROM loom.llm_response_cache WHERE org = {org:String}"
    prec = "SELECT question FROM loom.memory_ask_precedents WHERE org = {org:String}"
    assert _column(ch_client, org, cache) == [f"{org}-bob"]
    assert _column(ch_client, org, prec) == ["of bob"]
    # every stored row of the step's table, stamped or not
    table = USER_HIT_KEYS[name][0][0]
    stored = f"SELECT user_id FROM {table} WHERE org = {{org:String}}"
    assert _column(ch_client, org, stored) == ["bob"]
    assert _served(ch_client, org, name, "bob") == listed["bob"]


async def test_a_user_erasure_deletes_the_orgs_cached_responses_that_list_no_key(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """`erasure.request` for the user `u1`, sent to the server: the saga's cache step
    deletes the org's cached responses that list no key with a mutation on the server's
    own table, and the saga's census runs there. Fails when a cached response of the org
    that lists no key stays, in either namespace, or when one that lists a key of another
    user or one of another org is deleted."""
    org, other = unique_org("ernokey"), unique_org("ernokey")
    ch_client.insert(
        "loom.llm_response_cache",
        [
            ["m", f"{org}-a", org, "a", "x", []],
            ["m", f"{org}-b", org, "b", "x", []],
            ["m", f"{org}-k2", org, "a", "x", ["k2"]],
            ["m", f"{other}-a", other, "a", "x", []],
        ],
        column_names=["model", "key", "org", "namespace", "text", "window_keys"],
    )
    cache = "SELECT key FROM loom.llm_response_cache WHERE org = {org:String}"
    assert _column(ch_client, org, cache) == [f"{org}-a", f"{org}-b", f"{org}-k2"]
    assert _column(ch_client, other, cache) == [f"{other}-a"]
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    body = {"org": org, "scope_type": "user_id", "scope_value": "u1", "requester": "ops@loom.test"}
    receipt: dict[str, Any] = {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        for _ in range(3):  # sent again while a step left rows
            r = await past_rate_limit(
                lambda: client.post(
                    "/v1/erasure.request", json=body, headers={"Authorization": f"Bearer {admin}"}
                )
            )
            assert r.status_code == 200, r.text[:400]
            receipt = r.json()
            if receipt["status"] == "completed":
                break
    assert receipt["status"] == "completed", receipt
    assert _column(ch_client, org, cache) == [f"{org}-k2"]
    assert _column(ch_client, other, cache) == [f"{other}-a"]


async def test_a_statement_a_step_sends_again_is_a_command_of_its_own_on_the_live_table(
    ch_client, ch, caplog: pytest.LogCaptureFixture
) -> None:
    """`llm_response_cache.delete` run twice in one saga, each run over one cached response
    of the org that lists no key, so both send the statement that binds the org alone.
    Fails when a run leaves its row, when a wait lists no command for its tag, or when the
    two sends are not two finished commands whose tags are equal but for the 32 characters
    each send adds."""
    org = unique_org("ersent")
    cache = "SELECT key FROM loom.llm_response_cache WHERE org = {org:String}"
    with (
        caplog.at_level(logging.WARNING, logger=erasure_mutations.log.name),
        erasure_mutations.saga_scope(f"erasure-{org}"),
    ):
        for n in range(2):
            ch_client.insert(
                "loom.llm_response_cache",
                [["m", f"{org}-{n}", org, "a", "x", []]],
                column_names=["model", "key", "org", "namespace", "text", "window_keys"],
            )
            deleted = await _run(
                "llm_response_cache.delete", graph_steps.delete_llm_response_cache_by_user, org, ch
            )
            assert deleted == 1
            assert _column(ch_client, org, cache) == []
    # what a wait logs when it lists no command for its tag
    warned = [record.getMessage() for record in caplog.records]
    assert not any("never appeared in system.mutations" in text for text in warned), warned
    db, table = split_table("loom.llm_response_cache")
    commands = ch_client.query(
        "SELECT command, is_done FROM system.mutations WHERE database = {db:String} "
        "AND table = {t:String} AND command LIKE {pat:String}",
        parameters={"db": db, "t": table, "pat": f"%erasure:erasure-{org}:%"},
    ).result_rows
    assert len(commands) == 2 and all(done for _, done in commands), commands
    texts = [text for text, _ in commands]
    assert texts[0] != texts[1]
    # Each command carries the saga mark and the tag of this send, each in an equality.
    mark = f"erasure:erasure-{org}:"
    sends = []
    for text in texts:
        tags = re.findall(r"'(erasure:[^']+)'", text)
        assert tags.count(mark) == 2, text
        send, repeated = [tag for tag in tags if tag != mark]
        assert send == repeated and re.fullmatch(re.escape(mark) + r"[0-9a-f]{96}", send), text
        sends.append(send)
    first, second = sends
    assert first != second and first[:-32] == second[:-32]
