"""Cached answers get a key axis; the user saga reaches the
cache, the precedents and the communities; `memory.redact` deletes cached
text by key; `agent_events.scrub` scrubs the memory key and the identifier
entries of `args`; a namespace erasure deletes the precedents asked in the namespace or
naming a memory row of it, and a user and a namespace saga move the org's write mark
around their steps; a user step that deletes a row a window lists under the row's own
key stamps the row, then deletes the cached answers and precedents that list it. CH-free
— statements are read back from recording stubs — but for the cases that run a step's
statements on clickhouse-local."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

import server.erasure.app.saga as h
import server.memory.store as memory_repo
from server.core.audit_label import unread_labels_sql
from server.core.ch_params import FIELD_BYTES, folded_names, spelled
from server.core.naming import shadow_of
from server.erasure.app import owner_notices
from server.erasure.app.saga_steps import (
    DOCUMENT_PEOPLE_STEP,
    NAMESPACE_STEPS,
    USER_STEPS,
    authority_steps,
)
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import predicates as erasure_predicates
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store import steps_memory as memory_steps
from server.llm import cache as lc
from server.llm.cache import CachedLLMClient, cache_key
from server.memory.store.history import HistoryTarget
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.test_llm_response_cache import _CH, _Inner, _mem, _settle


class _RecCH:
    """`keys` answers the read of the user's keys; `rows` every other read that is not
    a system.mutations poll."""

    def __init__(
        self, count: int = 3, keys: list[str] | None = None, rows: list[dict] | None = None
    ) -> None:
        self.count = count
        self.keys = keys or []
        self.rows = rows or []
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        if " AS keys" in sql:
            self.reads.append((" ".join(sql.split()), dict(params or {})))
            return {"keys": self.keys}
        self.queries.append((" ".join(sql.split()), dict(params or {})))
        if "agent_spend_hourly" in sql:
            return {"n": 0}  # the spend rollup holds none of the user's rows
        return {"n": self.count}

    async def execute(self, sql, params=None):
        self.commands.append((" ".join(sql.split()), dict(params or {})))

    async def query_all(self, sql, params=None):
        if "startsWith(t.name, '_provider_rebuild_')" in sql:
            return []
        if "system.mutations" not in sql:
            self.reads.append((" ".join(sql.split()), dict(params or {})))
            return self.rows
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


# The user's keys and those of the summaries built from them, from the current rows and
# the history, paired with the user's (namespace, src:key); its shape is pinned below.
# What it matches: tests/integration/test_erasure_consolidated_quotes_live_ch.py.
_QUOTED_KEYS = erasure_predicates.USER_QUOTED_KEY_LIST
# What the two answer steps bind and the census counts their tables by: each quoted key
# and the current-state observation of it. The code answers keep the quoted keys.
_LISTED_KEYS = erasure_predicates.USER_LISTED_KEY_LIST


def test_the_quoted_keys_read_the_summaries_rows_and_history_by_the_users_pairs() -> None:
    assert "FROM loom.memory FINAL" in _QUOTED_KEYS
    assert "UNION ALL SELECT" in _QUOTED_KEYS and "FROM loom.memory_versions" in _QUOTED_KEYS
    # a summary is the user's by its (namespace, src:key) pair, not by key alone
    assert "has(tags, 'consolidated')" in _QUOTED_KEYS
    assert "arrayMap(t -> (toString(namespace), t), tags)" in _QUOTED_KEYS
    assert "groupUniqArray((toString(namespace), concat('src:', memory_key)))" in _QUOTED_KEYS
    assert "user_id = {uid:String}" in _QUOTED_KEYS


# ---------------------------------------------------------------------------
# the cache writer fills window_keys from the ask's window
# ---------------------------------------------------------------------------


async def test_the_cache_row_carries_the_window_keys_the_call_rendered() -> None:
    ch = _CH()
    lc.set_window_keys(["k1", "k2", "k1", "", None])
    try:
        await CachedLLMClient(_Inner(), org="o", ch=ch, table="loom.t").complete(
            "sys", "u", max_tokens=100
        )
        await _settle()
        assert len(ch.inserts) == 1
        row = ch.inserts[0][1][0]
        assert row["window_keys"] == ["k1", "k2"]  # ordered, de-duplicated, no blanks
        # the published keys stay: a later call stores the same list
        await CachedLLMClient(_Inner(), org="o", ch=ch, table="loom.t").complete(
            "sys", "v", max_tokens=100
        )
        assert lc.current_window_keys() == ("k1", "k2")
        await _settle()
        assert ch.inserts[1][1][0]["window_keys"] == ["k1", "k2"]
    finally:
        lc.set_window_keys([])
    # with no keys published there is no window: the row has no key axis
    await CachedLLMClient(_Inner(), org="o", ch=ch, table="loom.t").complete(
        "sys", "w", max_tokens=100
    )
    await _settle()
    assert ch.inserts[2][1][0]["window_keys"] == []


def test_the_cache_key_does_not_change_with_the_window_keys() -> None:
    """The key is the prompt; the window keys are a column beside it, so
    every row cached without window keys still hits and the hit rate is untouched."""
    lc.set_window_keys(["a"])
    k1 = cache_key("s", "u", 100)
    lc.set_window_keys(["b", "c"])
    k2 = cache_key("s", "u", 100)
    lc.set_window_keys([])
    assert k1 == k2 == cache_key("s", "u", 100)


async def test_a_synthesis_stores_the_keys_the_ask_published() -> None:
    """A synthesis sets no keys of its own: its row lists what the ask published once its
    window was settled, the pool's keys and those of the ranked rows outside it, and the
    list stays for the calls that follow (the judge). Fails when a synthesis stores the
    keys of its window alone."""
    from server.memory.app.ask import synthesis

    ch = _CH()
    window = [_mem("k1", "The dose is 20 mg."), _mem("k2", "Taken at breakfast.")]
    synthesis._publish_window_keys(window, [_mem("past-window", "Refilled monthly.")])
    try:
        await synthesis._synthesize(
            CachedLLMClient(_Inner(), org="o", ch=ch, table="loom.t"), "dose?", list(window)
        )
        await _settle()
        assert ch.inserts[0][1][0]["window_keys"] == ["k1", "k2", "past-window"]
        assert lc.current_window_keys() == ("k1", "k2", "past-window")
    finally:
        lc.set_window_keys([])


def test_the_cache_table_insert_is_projected_onto_the_live_columns() -> None:
    """A service whose table lacks the axis column still stores the row, minus the axis
    (the schema-skew projection), instead of losing every cache write."""
    from server.core.ch import PROJECTED_TABLES

    assert "loom.llm_response_cache" in PROJECTED_TABLES


# ---------------------------------------------------------------------------
# the user saga's three new steps and their statements
# ---------------------------------------------------------------------------


async def test_user_saga_runs_the_cache_steps_after_the_tombstone_with_no_communities_step(
    monkeypatch,
) -> None:
    import server.erasure.app.backends as eb

    calls: list[str] = []

    async def fake_do_step(*, step_name, step_fn, completed, row, **kw):
        calls.append(step_name)
        return SimpleNamespace(step=step_name, rows_affected=0, notes="")

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(h, "_do_step", fake_do_step)
    monkeypatch.setattr(eb, "all_backends", list)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", _noop)
    monkeypatch.setattr(h, "pin_person_hashes", _noop)  # no directory to read
    await h._saga_user_id("o", "alice", completed=set(), row={})
    for step in ("graph_links.delete", "llm_response_cache.delete", "ask_precedents.delete"):
        assert step in calls, step
    # the communities go inside graph_links.delete, which reads ownership from the edge
    # links before they go
    assert "entity_communities.delete" not in calls
    # the text stores follow the memory tombstone (their predicate reads the user's keys)
    assert calls.index("memory.tombstone") < calls.index("llm_response_cache.delete")
    assert calls.index("memory.tombstone") < calls.index("ask_precedents.delete")
    assert calls[-1] == "verify.residue"


def test_registry_gives_the_three_tables_a_user_predicate_and_an_owner() -> None:
    owners = erasure_census.step_owners("user_id")
    assert owners["llm_response_cache.delete"] == ("loom.llm_response_cache",)
    assert owners["ask_precedents.delete"] == ("loom.memory_ask_precedents",)
    assert "loom.entity_communities" in owners["graph_links.delete"]
    assert erasure_census.steps_to_reopen({"loom.llm_response_cache": 3}, "user_id") == {
        "llm_response_cache.delete"
    }
    assert erasure_census.steps_to_reopen(
        {"memory_ask_precedents": 1, "entity_communities": 2}, "user_id"
    ) == {
        "ask_precedents.delete",
        "graph_links.delete",
    }
    by_table = {s.table: s for s in erasure_census._CENSUS}
    assert _LISTED_KEYS == (
        f"arrayFlatten(arrayMap(k -> [k, concat('observation:', k)], {_QUOTED_KEYS}))"
    )
    # the cache by key, or by an empty list stored up to the recorded second
    assert by_table["loom.llm_response_cache"].user_pred == (
        f"(hasAny(window_keys, {_LISTED_KEYS}) OR "
        "(empty(window_keys) AND created_at <= {recorded_at:DateTime}))"
    )
    assert by_table["loom.memory_ask_precedents"].user_pred == (
        f"hasAny(arrayConcat(window_keys, cited_keys), {_LISTED_KEYS})"
    )
    assert f"hasAny(memory_keys, {_QUOTED_KEYS})" in by_table["loom.code_answers"].user_pred
    assert "observation:" not in by_table["loom.code_answers"].user_pred
    # the graph tables stay namespace-only: ownership is not re-derivable after the links go
    assert by_table["loom.entity_edges"].user_pred is None


def test_cache_and_precedent_user_deletes_match_by_window_key_within_the_org() -> None:
    ch = _RecCH(count=3, keys=["k1", "k2"])
    n = asyncio.run(graph_steps.delete_llm_response_cache_by_user("o", "alice", ch=ch))
    assert n == 6  # three by key, then three that list none
    # the keys are read with the census's own subquery, then bound
    ((read_sql, read_params),) = ch.reads
    assert read_sql == f"SELECT {_LISTED_KEYS} AS keys" and read_params == {
        "org": "o",
        "uid": "alice",
    }
    (count_sql, count_params), _ = ch.queries
    (mut_sql, mut_params), _ = ch.commands
    assert count_sql == (
        "SELECT count() AS n FROM loom.llm_response_cache WHERE org = {org:String} "
        "AND hasAny(window_keys, {keys:Array(String)})"
    )
    assert mut_sql.startswith(
        "ALTER TABLE loom.llm_response_cache DELETE WHERE (org = {org:String} "
        "AND hasAny(window_keys, {keys:Array(String)}))"
    )
    assert count_params == {"org": "o", "keys": ["k1", "k2"]} and mut_params["keys"] == ["k1", "k2"]
    assert "namespace" not in count_sql  # an all_mine window spans namespaces; the key is the axis

    ch = _RecCH(count=1, keys=["k1"])
    asyncio.run(graph_steps.delete_ask_precedents_by_user("o", "alice", ch=ch))
    assert ch.reads == [(f"SELECT {_LISTED_KEYS} AS keys", {"org": "o", "uid": "alice"})]
    sql, _ = ch.commands[0]
    assert sql.startswith(
        "ALTER TABLE loom.memory_ask_precedents DELETE WHERE (org = {org:String} "
        "AND hasAny(arrayConcat(window_keys, cited_keys), {keys:Array(String)}))"
    )
    # no keys, no statement
    ch = _RecCH(count=1)
    assert asyncio.run(graph_steps.delete_ask_precedents_by_user("o", "alice", ch=ch)) == 0
    assert ch.commands == [] and ch.queries == []
    # the code answers name memories alone: they are read by the quoted keys
    ch = _RecCH(count=1, keys=["k1"])
    asyncio.run(graph_steps.delete_code_answers_by_user("o", "alice", ch=ch))
    assert ch.reads == [(f"SELECT {_QUOTED_KEYS} AS keys", {"org": "o", "uid": "alice"})]


def test_a_user_erasure_deletes_the_orgs_cached_responses_that_list_no_key_after_those_it_deletes_by_key() -> (
    None
):
    """Fails when the cache step of a user erasure sends no delete of the org's cached
    responses that list no key, sends it before its deletes by key or once a slice of
    keys, sends it only for a user who has a key, or bounds it by the recorded second."""
    count = "SELECT count() AS n FROM loom.llm_response_cache WHERE org = {org:String} AND "
    delete = "ALTER TABLE loom.llm_response_cache DELETE WHERE (org = {org:String} AND "
    by_key, no_key = "hasAny(window_keys, {keys:Array(String)})", "empty(window_keys)"

    def sent_for_no_key(sql: str, params: dict[str, Any]) -> None:
        # the command goes on with the tag term and the settings, and binds the tag
        assert sql.startswith(f"{delete}{no_key})")
        assert params["org"] == "org-a" and not {"keys", "recorded_at"} & set(params)

    ch = _RecCH(count=2, keys=["k1"])
    assert asyncio.run(graph_steps.delete_llm_response_cache_by_user("org-a", "u1", ch=ch)) == 4
    assert ch.queries == [
        (count + by_key, {"org": "org-a", "keys": ["k1"]}),
        (count + no_key, {"org": "org-a"}),
    ]
    (keyed_sql, keyed_params), last = ch.commands
    assert keyed_sql.startswith(f"{delete}{by_key})") and keyed_params["keys"] == ["k1"]
    sent_for_no_key(*last)
    # a user with no key: the one statement
    ch = _RecCH(count=2)
    assert asyncio.run(graph_steps.delete_llm_response_cache_by_user("org-a", "u1", ch=ch)) == 2
    assert ch.queries == [(count + no_key, {"org": "org-a"})]
    (only,) = ch.commands
    sent_for_no_key(*only)
    # keys that take two slices: a delete by key for each slice, then the one statement
    long_keys = ["k" * (FIELD_BYTES // 2), "m" * (FIELD_BYTES // 2)]
    ch = _RecCH(count=2, keys=long_keys)
    assert asyncio.run(graph_steps.delete_llm_response_cache_by_user("org-a", "u1", ch=ch)) == 6
    assert [sql for sql, _ in ch.queries] == [count + by_key, count + by_key, count + no_key]
    assert [p.get("keys") for _, p in ch.queries] == [[long_keys[0]], [long_keys[1]], None]
    *keyed, last = ch.commands
    assert all(sql.startswith(f"{delete}{by_key})") for sql, _ in keyed)
    assert [p["keys"] for _, p in keyed] == [[long_keys[0]], [long_keys[1]]]
    sent_for_no_key(*last)


def test_communities_leave_when_only_the_users_memories_linked_the_entity() -> None:
    ch = _RecCH(count=2, rows=[{"h": 7}])
    asyncio.run(graph_steps.delete_entity_communities_by_user("o", "alice", ch=ch))
    ((read_sql, read_params),) = ch.reads
    assert read_sql.startswith(
        "SELECT cityHash64(namespace, entity) AS h FROM (SELECT namespace, entity FROM ("
    )
    assert (
        "SELECT namespace, entity_a AS entity, memory_key FROM loom.entity_edge_memories FINAL WHERE org = {org:String} UNION ALL SELECT namespace, entity_b AS entity, memory_key FROM loom.entity_edge_memories FINAL"
        in read_sql
    )
    having = read_sql.split("HAVING", 1)[1]
    assert (
        "(SELECT namespace, memory_key FROM loom.memory WHERE org = {org:String} AND user_id = {uid:String})"
        in having
    )
    assert "has(tags, 'consolidated')" in having and "FROM loom.memory_versions" in having
    assert read_params == {"org": "o", "uid": "alice"}
    sql, params = ch.commands[0]
    # a row LABELLED by such an entity goes too: the label text is the residue
    assert sql.startswith(
        "ALTER TABLE loom.entity_communities DELETE WHERE (org = {org:String} AND "
        "(cityHash64(namespace, entity) IN {entities:Array(UInt64)} "
        "OR cityHash64(namespace, label) IN {entities:Array(UInt64)}))"
    )
    assert params["entities"] == [7]


def test_census_user_scope_counts_the_three_tables_with_the_step_predicates() -> None:
    ch = _RecCH(count=0)
    out = asyncio.run(
        erasure_census.residue_census(
            "o", "user_id", "alice", ch=ch, contact_keys=[], spellings=["alice"]
        )
    )
    by_table = {sql.split("FROM ")[1].split()[0]: sql for sql, _ in ch.queries}
    bound = {sql.split("FROM ")[1].split()[0]: params for sql, params in ch.queries}
    assert out["loom.llm_response_cache"] == 0
    assert "hasAny(window_keys," in by_table["loom.llm_response_cache"]
    # the responses that list no key count up to the second the erasure was recorded in
    assert (
        "empty(window_keys) AND created_at <= {recorded_at:DateTime}"
        in by_table["loom.llm_response_cache"]
    )
    assert "recorded_at" in bound["loom.llm_response_cache"]
    assert "hasAny(arrayConcat(window_keys, cited_keys)," in by_table["loom.memory_ask_precedents"]
    assert (
        "(namespace, entity) IN (SELECT namespace, entity FROM ("
        in by_table["loom.entity_communities"]
    )
    # the namespace census of the same tables is unchanged
    ch = _RecCH(count=0)
    asyncio.run(erasure_census.residue_census("o", "namespace", "ns", ch=ch))
    by_table = {sql.split("FROM ")[1].split()[0]: sql for sql, _ in ch.queries}
    assert (
        "namespace = {ns:String}" in by_table["loom.llm_response_cache"]
        and "hasAny" not in by_table["loom.llm_response_cache"]
        and "empty(" not in by_table["loom.llm_response_cache"]
    )


# ---------------------------------------------------------------------------
# memory.redact deletes the cached text by key
# ---------------------------------------------------------------------------


def test_redact_by_key_statements_are_org_scoped_has_lookups() -> None:
    """The delete of the cached answers, and of the precedents, that list a key matches
    the key across the org, and the number it answers is of the rows an ask of the
    redacted memory's namespace stored, read by the statement that counts them all."""
    ch = _RecCH(count=2)
    every_row = ch.query_one

    async def counted(sql: str, params: Any = None) -> dict[str, int]:
        return {**(await every_row(sql, params)), "reported": 1}

    ch.query_one = counted  # type: ignore[method-assign]
    n = asyncio.run(
        memory_repo.delete_llm_response_cache_by_key("o", "user_employer", namespace="n", ch=ch)
    )
    assert n == 1
    ((count_sql, count_params),) = ch.queries
    assert count_sql.startswith("SELECT count() AS n, countIf(namespace = {ns:String}) AS reported")
    assert count_params["ns"] == "n"
    sql, params = ch.commands[0]
    assert sql.startswith(
        "ALTER TABLE loom.llm_response_cache DELETE WHERE org = {org:String} AND has(window_keys, {key:String})"
    )
    assert params["org"] == "o" and params["key"] == "user_employer"
    ch = _RecCH(count=1)
    n = asyncio.run(
        memory_repo.delete_ask_precedents_by_key("o", "user_employer", namespace="n", ch=ch)
    )
    assert n == 0, "the stand-in's count names no row of the namespace"
    ((count_sql, count_params),) = ch.queries
    assert count_sql.startswith("SELECT count() AS n, countIf(namespace = {ns:String}) AS reported")
    assert count_params["ns"] == "n"
    assert "has(arrayConcat(window_keys, cited_keys), {key:String})" in ch.commands[0][0]


def test_a_count_by_key_leaves_the_rows_of_keys_counted_before() -> None:
    """`loom restore-carry apply`'s dry run: a row that also holds a key an earlier entry
    counted is counted there, by the same array the delete reads; nothing is deleted."""
    for delete, keys in (
        (memory_repo.delete_llm_response_cache_by_key, "window_keys"),
        (memory_repo.delete_code_answers_by_key, "memory_keys"),
        (memory_repo.delete_ask_precedents_by_key, "arrayConcat(window_keys, cited_keys)"),
    ):
        ch = _RecCH(count=1)
        count = delete("o", "b", namespace=None, apply=False, besides=["a"], ch=ch)
        assert asyncio.run(count) == 1
        ((sql, params),) = ch.queries
        assert sql.endswith(
            f"has({keys}, {{key:String}}) AND NOT hasAny({keys}, {{besides:Array(String)}})"
        )
        assert params["besides"] == ["a"] and ch.commands == []


_MEMORY = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize(
    ("target_sha", "head_sha"),
    [("c" * 64, "d" * 64), ("c" * 64, "c" * 64), ("0", "0")],
    ids=["other-text", "same-text", "no-hashes"],
)
async def test_redact_handler_reports_the_cache_and_precedent_rows_it_deleted(
    monkeypatch, target_sha: str, head_sha: str
) -> None:
    """The live head holds other text, or (after a pin or a touch) the text of the version
    redacted, or both were stored without a content hash and hold the same placeholder
    for one. Fails when the operands, the suggestions or the drafts go while the head
    still serves their text, or stay because two placeholders compare equal: those name
    no text."""
    from server.memory.app import curation as cur

    target = {
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": "user_employer",
        "version": 7,
        "tombstoned_at": None,
        "content_sha256": target_sha,
    }

    async def _find(org, mid, _version):
        return HistoryTarget.from_row({**target, "org": org, "memory_id": mid})

    events: list[str] = []

    def _stamp() -> int:
        events.append("stamp")
        return 1

    async def _head(identity, key, *, fresh=False, strong=False, scope=None):
        events.append("read")
        return SimpleNamespace(
            memory_id=_MEMORY,
            namespace="n",
            version=9,
            pinned=False,
            locked_until=None,
            lock_mode="",
            redacted_at=None,
            content_sha256=head_sha,
        )

    async def _heads(identity, key, *, scope, strong):
        return [await _head(identity, key)]  # the key's head under its own name alone

    async def _scope(org, ns, role, *, hides_answer=True, files_row=False):
        return True

    redacted: list[tuple[Any, ...]] = []

    async def _redact_versions(key, mid, version, *, head, **_):
        redacted.append((key, mid, version, head))
        return [12]  # a later copy of the version's text on the key, scrubbed with it

    traced: list[tuple[Any, ...]] = []

    async def _copy_traces(key, mid, first, last):
        traced.append((key, mid, first, last))
        return {""}

    deleted: list[tuple[str, str, str]] = []
    counted_in: list[str] = []  # the namespace whose rows each delete counts
    facts: list[tuple[Any, ...]] = []

    async def _facts(key, sha, *, ch=None):
        # with the versions stamped and the deletes made before it
        facts.append((key, sha, len(redacted) + len(deleted)))
        return 1

    async def _cache(org, key, *, namespace, ch=None):
        deleted.append(("cache", org, key))
        counted_in.append(namespace)
        return 2

    async def _prec(org, key, *, namespace, ch=None):
        deleted.append(("prec", org, key))
        counted_in.append(namespace)
        return 1

    async def _code(org, key, *, namespace, ch=None):
        deleted.append(("code", org, key))
        counted_in.append(namespace)
        return 3

    monkeypatch.setattr(memory_repo, "find_history_target", _find)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", _heads)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", _head)

    scrubbed: list[tuple[Any, ...]] = []

    async def _derivatives(
        *ident: Any,
        head_live: bool,
        live_link_inputs: str,
        through: int,
        redacted_sha: str,
        live_sha: str,
        set_chunks_kept: list[str] | None,
    ) -> list[str]:
        scrubbed.append((*ident, head_live, live_link_inputs, redacted_sha, live_sha))
        assert set_chunks_kept is None  # ClickHouse is the authority here
        return ["scrub"]

    async def _live_inputs(org: str, head: Any) -> str:
        return "head-inputs"

    async def _run(scrubs: list[str], *, apply: bool) -> dict[str, int]:
        assert scrubs == ["scrub"] and apply is True
        return {}

    async def _profiles(org, namespace, user_id, memory_id):
        return []

    async def _no_shared_copies(org, namespace, source):
        return []

    suggested: list[tuple[str, ...]] = []

    async def _no_suggestions(org, namespace, key, memory_id, sha):
        suggested.append((org, namespace, key, memory_id, sha))
        return 0

    monkeypatch.setattr(memory_repo, "profile_keys_built_from", _profiles)
    monkeypatch.setattr(memory_repo, "shared_copies", _no_shared_copies)
    monkeypatch.setattr(memory_repo, "redact_versions", _redact_versions)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", _facts)
    monkeypatch.setattr(memory_repo, "copy_traces", _copy_traces)
    monkeypatch.setattr(memory_repo, "next_version", _stamp)
    announced: list[tuple[str, int]] = []

    async def _announce(changes: list[Any]) -> int:
        announced.extend((event, int(change["version"])) for event, change in changes)
        return len(changes)

    monkeypatch.setattr(cur.webhooks, "announce", _announce)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", _derivatives)
    monkeypatch.setattr(cur, "_live_link_inputs", _live_inputs)
    monkeypatch.setattr(memory_repo, "run_scrubs", _run)
    monkeypatch.setattr("server.auth.authz.row_in_scope", _scope)
    monkeypatch.setattr("server.memory.domain.lock.assert_unlocked", lambda *a, **kw: None)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", _cache)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", _prec)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", _code)
    monkeypatch.setattr("server.memory.app.link_suggestions.scrub_redacted", _no_suggestions)
    purged: list[tuple[str, list[str], list[tuple[str, str, str, str]]]] = []

    async def _purge_requests(org, namespaces, keys, *, through=None, kept=None, ch=None):
        assert through is None and kept is None  # the store's own redaction: every request
        purged.append((org, list(namespaces), list(keys)))

    monkeypatch.setattr("server.memory.store.change_requests.purge_keys", _purge_requests)
    inp = SimpleNamespace(
        org="o",
        memory_id=_MEMORY,
        version=7,
        reason="leak",
        redacted_by="ops",
    )
    out = await cur.handle_memory_redact(inp)
    # the model response cache's rows and code.ask's cached answers, and the precedents,
    # counted in the redacted memory's namespace
    assert out.redacted is True and out.cache_rows_deleted == 5 and out.precedent_rows_deleted == 1
    assert counted_in == ["n", "n", "n"]
    # The key and the live head the handler checked go with the scrub, for its
    # transaction to recheck.
    key = ("o", "n", "a", "u", "s", "user_employer")
    assert redacted == [(key, inp.memory_id, 7, (_MEMORY, 9))]
    # The operands stated beside the redacted text at the key go too, by the hash of the
    # version redacted. They go first, before a version is stamped and before the
    # deletes of what quotes the key. A head that still holds the text keeps them: they
    # are its operands. So do the suggestions bound to the version.
    same_text = target_sha == head_sha == "c" * 64
    assert facts == ([] if same_text else [(key, target_sha, 0)])
    bound = ("o", "n", "user_employer", inp.memory_id, target_sha)
    assert suggested == ([] if same_text else [bound])
    # The copy's trace, for a plan item: not read while the head holds the redacted
    # version's text, whose drafts stay too. Two versions stored without a content hash
    # hold no common text.
    assert traced == ([] if same_text else [(key, inp.memory_id, 12, 12)])
    assert announced == [("memory.redacted", 7), ("memory.redacted", 12)]
    # The stamp that bounds the search-row purge is taken before the head is read.
    assert events[:2] == ["stamp", "read"]
    # The key's derived rows are scrubbed too; the head is live, so its text stays.
    # The redacted version's hash goes too: its search rows go whatever their stamp.
    assert scrubbed == [
        ("o", "n", "a", "u", "s", "user_employer", True, "head-inputs", target_sha, head_sha)
    ]
    assert deleted == [
        ("cache", "o", "user_employer"),
        ("code", "o", "user_employer"),
        ("prec", "o", "user_employer"),
    ]
    # The requests agents made to change the key go too: one may quote the redacted text.
    assert purged == [("o", ["n", "n~derived"], [("a", "u", "s", "user_employer")])]


# ---------------------------------------------------------------------------
# agent_events.scrub reaches memory_key and the identifier entries of args
# ---------------------------------------------------------------------------


def test_events_scrub_rewrites_memory_key_and_identifier_args_in_both_streams() -> None:
    from server.observability.event_args import IDENTITY_KEYS

    ch = _RecCH(count=5)
    naming = ["alice", "alice@example.com"]
    n = asyncio.run(memory_steps.scrub_events_by_user("o", "alice", ["alice"], naming, ch=ch))
    assert n == 10
    *scrubs, (wait, _) = ch.commands  # then the spend rollup's wait, with no row to delete
    assert wait == "SYSTEM WAIT VIEW loom.agent_spend_hourly_refresh"
    # A gateway's end user is named by its subject too, and a call answered to the user by
    # its audience, under any of their spellings.
    audience = (
        f"has(arrayMap(s -> concat('user:', s), {folded_names('spellings')}), lowerUTF8(audience))"
    )
    # A call made with a token whose `subject` is a spelling of the entry list, or carried
    # for them, is named by that `subject`, which does not start with `user:`, and a call
    # their token carried by its `impersonated_by`, on a row whose `subject` is the user's
    # own `user:<id>` or no end user's.
    by_subject = f"(NOT startsWith(subject, 'user:') AND {spelled('subject', 'naming')})"
    carried_by = (
        "((subject = {p:String} OR NOT startsWith(subject, 'user:')) "
        f"AND {spelled('impersonated_by', 'naming')})"
    )
    by_column = (
        f"(user_id = {{uid:String}} OR subject = {{p:String}} OR {audience} "
        f"OR {by_subject} OR {carried_by})"
    )
    # An entry of a call of another caller names the user alone or after `user:`, under a
    # spelling of the entry list, which is bound apart from the user's spellings, whole or
    # as the ledger stored it cut, folded as the entry is.
    listed = folded_names("naming")
    forms = f"arrayConcat({listed}, arrayMap(s -> concat('user:', s), {listed}))"
    entry = (
        "k IN ('out_read_user_id', 'out_subject', 'read_user_id', 'subject') AND "
        f"has(arrayConcat({forms}, arrayMap(f -> if(lengthUTF8(f) > 200, "
        f"concat(substringUTF8(f, 1, 199), '…'), f), {forms})), lowerUTF8(v))"
    )
    # A row's labels name the user when a string of their JSON is such a spelling. Labels
    # an erasure rewrote hold the entry no reader is served, and are not taken again.
    unread = unread_labels_sql()
    labels_name_user = (
        f"row_labels != '' AND row_labels != {unread} AND arrayExists(f -> "
        f"position(lowerUTF8(row_labels), concat('\"', f, '\"')) > 0, {forms})"
    )
    # A row with a column an erasure rewrote beside labels it kept is taken for its labels.
    labels_left = (
        f"row_labels != '' AND row_labels != {unread} AND (user_id = '<erased>' "
        "OR subject = '<erased>' OR audience = '<erased>' OR impersonated_by = '<erased>')"
    )
    for table, (sql, params) in zip(
        ("loom.agent_events", "loom.agent_events_private"), scrubs, strict=True
    ):
        # The user's own calls lose their user_id; a call answered to them keeps its
        # caller's, and a call selected by an entry alone keeps its `memory_key` too.
        assert sql.startswith(
            f"ALTER TABLE {table} UPDATE user_id = if(user_id = {{uid:String}} OR subject = {{p:String}}, '<erased>', user_id), "
            f"memory_key = if({by_column} AND memory_key != '', '<erased>', memory_key), "
            f"args = mapApply((k, v) -> (k, if((({by_column} AND k IN ("
        )
        for key in (
            "memory_key",
            "memory_id",
            "thread_id",
            "block_key",
            "entity",
            "subject",
            "out_memory_key",
            "_sha256",
            "recall_cause",
        ):
            assert f"'{key}'" in sql, key
        assert f")) OR ({entry}) OR k = '_sha256') AND v != '', '<erased>', v)), args), " in sql
        assert (
            f"WHERE (org = {{org:String}} AND ({by_column} "
            f"OR mapExists((k, v) -> {entry}, args) OR {labels_name_user} OR {labels_left}))" in sql
        )
        # A row a column selects loses its labels with what it pointed at; a row its labels
        # select loses them and the digest of its arguments.
        assert (
            f"row_labels = if(row_labels != '' AND ({by_column} OR {labels_name_user} "
            f"OR {labels_left}), {unread}, row_labels)" in sql
        )
        assert f"subject = if(subject = {{p:String}} OR {by_subject}, '<erased>', subject)" in sql
        assert f"impersonated_by = if({carried_by}, '<erased>', impersonated_by)" in sql
        assert f"audience = if({audience}, '<erased>', audience)" in sql
        assert (params["uid"], params["p"], params["spellings"], params["naming"]) == (
            "alice",
            "user:alice",
            ["alice"],
            naming,
        )
    # the identity tuple never reaches args (event_args strips it); the scrub list is the rest
    assert not (set(memory_steps.ARGS_SCRUB_KEYS) & IDENTITY_KEYS)
    assert erasure_census.STEP_ONLY_TABLES["agent_events.scrub"] == (
        "loom.agent_events",
        "loom.agent_events_private",
        "loom.agent_spend_hourly",
    )


@pytest.mark.parametrize("scope", ["namespace", "user_id"])
def test_every_census_table_has_an_owner_in_the_registry(scope: str) -> None:
    owners = set(sum(erasure_census.step_owners(scope).values(), ()))
    assert owners == set(erasure_census.census_tables(scope))


# ---------------------------------------------------------------------------
# a namespace erasure: the precedents by the namespace asked in or a window that names
# it, and the org's write mark around the steps of both sagas
# ---------------------------------------------------------------------------

_PRECEDENTS = "loom.memory_ask_precedents"
_ONE_NS = "(namespace = {ns:String} OR has(window_namespaces, {ns:String}))"
_NS_LIST = "(namespace IN {ns:Array(String)} OR hasAny(window_namespaces, {ns:Array(String)}))"


def test_a_namespace_erasure_deletes_the_precedents_asked_in_the_namespace_or_naming_a_memory_row_of_it() -> (
    None
):
    """Fails when `ask_precedents.delete` of a namespace selects by the `namespace` column
    alone, for one namespace or for a list, counts by another predicate than it deletes
    by, or leaves the org out of either statement."""
    ch = _RecCH(count=2)
    assert asyncio.run(graph_steps.delete_ask_precedents_by_namespace("org-a", "b", ch=ch)) == 2
    ((count_sql, count_params),) = ch.queries
    ((mut_sql, mut_params),) = ch.commands
    assert count_sql == (
        f"SELECT count() AS n FROM {_PRECEDENTS} WHERE org = {{org:String}} AND {_ONE_NS}"
    )
    assert mut_sql.startswith(
        f"ALTER TABLE {_PRECEDENTS} DELETE WHERE (org = {{org:String}} AND {_ONE_NS})"
    )
    assert count_params == {"org": "org-a", "ns": "b"}
    assert (mut_params["org"], mut_params["ns"]) == ("org-a", "b")

    scope = ["b", shadow_of("b")]
    ch = _RecCH(count=3)
    assert asyncio.run(graph_steps.delete_ask_precedents_by_namespace("org-a", scope, ch=ch)) == 3
    ((count_sql, count_params),) = ch.queries
    ((mut_sql, mut_params),) = ch.commands
    assert count_sql == (
        f"SELECT count() AS n FROM {_PRECEDENTS} WHERE org = {{org:String}} AND {_NS_LIST}"
    )
    assert mut_sql.startswith(
        f"ALTER TABLE {_PRECEDENTS} DELETE WHERE (org = {{org:String}} AND {_NS_LIST})"
    )
    assert count_params == {"org": "org-a", "ns": scope}
    assert (mut_params["org"], mut_params["ns"]) == ("org-a", scope)

    # The cached answers of a namespace: by the namespace asked in.
    ch = _RecCH(count=1)
    asyncio.run(graph_steps.delete_llm_response_cache_by_namespace("org-a", "b", ch=ch))
    ((count_sql, count_params),) = ch.queries
    assert count_sql == (
        "SELECT count() AS n FROM loom.llm_response_cache WHERE org = {org:String} "
        "AND namespace = {ns:String}"
    )
    assert count_params == {"org": "org-a", "ns": "b"}


def test_the_census_counts_a_namespaces_precedents_with_the_step_predicate() -> None:
    """Fails when the namespace census counts `loom.memory_ask_precedents` by another
    predicate than `ask_precedents.delete` deletes by, when a namespace list keeps `has`
    of one namespace, or when the table leaves the tables a namespace lookup reads by
    their `namespace` column."""
    assert erasure_predicates.PRECEDENT_NS_EQ == _ONE_NS
    assert erasure_mutations.ns_list_predicate(erasure_predicates.PRECEDENT_NS_EQ) == _NS_LIST
    by_table = {s.table: s for s in erasure_census._CENSUS}
    precedents = by_table[_PRECEDENTS]
    assert precedents.ns_pred is None
    assert precedents.ns_also == erasure_predicates.WINDOW_NS_HAS
    assert precedents.predicate("namespace") == erasure_predicates.PRECEDENT_NS_EQ
    assert _PRECEDENTS in erasure_census.namespace_tables()
    assert precedents.predicate("user_id") == erasure_predicates.USER_PRECEDENT_KEYS
    cache = by_table["loom.llm_response_cache"]
    assert cache.ns_pred is None and cache.ns_also is None


def _precedent(org: str, namespace: str, key: str, window: list[str]) -> str:
    return (
        f"INSERT INTO {_PRECEDENTS} (org, namespace, precedent_key, question, answer,"
        f" window_namespaces) VALUES ('{org}', '{namespace}', repeat('{key}', 64), 'q', 'a',"
        f" {window!r})"
    )


# (org, the namespace asked in, the key's digit, the row's window_namespaces)
_STORED = [
    ("org-a", "b", "1", ["b"]),
    ("org-a", "a", "2", ["a", "b"]),
    ("org-a", "a", "3", ["a"]),
    ("org-a", "a", "4", ["#chunk"]),
    ("org-a", "a", "5", [shadow_of("b")]),
    ("org-b", "b", "6", ["b"]),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "scope, deleted, left",
    [("b", 2, "3456"), (["b", shadow_of("b")], 3, "346")],
    ids=["one", "list"],
)
async def test_the_namespace_step_deletes_the_orgs_precedents_whose_window_names_the_scope(
    tmp_path: Path, scope: str | list[str], deleted: int, left: str
) -> None:
    """The step's count and its delete as real SQL. Fails when a precedent asked in
    another namespace whose window names a memory row of the scope stays, or when one of
    another org, or one whose window names no memory row of the scope, is deleted."""
    ch = KeptCH(tmp_path, ddl("memory_ask_precedents"), *(_precedent(*row) for row in _STORED))
    assert await graph_steps.delete_ask_precedents_by_namespace("org-a", scope, ch=ch) == deleted
    rows = await ch.query_all(
        f"SELECT substring(precedent_key, 1, 1) AS k FROM {_PRECEDENTS} ORDER BY k"
    )
    assert "".join(r["k"] for r in rows) == left
    # A second run of the step counts none of them.
    assert await graph_steps.delete_ask_precedents_by_namespace("org-a", scope, ch=ch) == 0


def _recorded_saga(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], tuple[Any, ...]]:
    """The saga's step names and its write marks in one list, in the order they ran: a
    step in `completed` is skipped as `_do_step` skips it, and no backend is configured.
    Answers the list and the entry of the org-wide erasure mark of `org-a`."""
    import server.erasure.app.backends as eb
    from server.core import namespace_write_marks

    calls: list[Any] = []

    async def fake_do_step(*, step_name, step_fn, completed, row, **kw):
        if step_name not in completed:
            calls.append(step_name)
        return SimpleNamespace(step=step_name, rows_affected=0, notes="")

    async def bump(*args: Any) -> None:
        calls.append(("mark", *args))

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(h, "_do_step", fake_do_step)
    monkeypatch.setattr(eb, "all_backends", list)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    monkeypatch.setattr(h, "pin_person_hashes", _noop)  # no directory to read
    return calls, ("mark", "org-a", namespace_write_marks.ORG_WIDE, "erasure")


@pytest.mark.parametrize("scope", ["b", ["a", "b"]], ids=["one", "list"])
async def test_a_namespace_saga_moves_the_orgs_write_mark_before_its_first_step_and_after_its_last(
    monkeypatch: pytest.MonkeyPatch, scope: str | list[str]
) -> None:
    """Fails when a namespace erasure, of one namespace or of a list, moves the org-wide
    mark other than twice: before its first step, and after the last step of
    `NAMESPACE_STEPS` and before the owners are told. A resumed saga whose steps are all
    completed moves both again."""
    calls, mark = _recorded_saga(monkeypatch)
    await h._saga_namespace("org-a", scope, completed=set(), row={})
    assert calls[0] == mark and calls[1] == owner_notices.CAPTURE_STEP
    second = calls.index(mark, 1)
    assert calls[second - 1] == authority_steps(NAMESPACE_STEPS)[-1][0]
    assert calls[second + 1] == owner_notices.NOTIFY_STEP
    assert [c for c in calls if isinstance(c, tuple)] == [mark, mark]

    steps = {c for c in calls if isinstance(c, str)}
    calls.clear()
    await h._saga_namespace("org-a", scope, completed=steps, row={})
    assert calls == [mark, mark]


async def test_a_user_saga_moves_the_orgs_write_mark_before_its_first_step_and_again_before_the_external_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user erasure moves the org-wide mark other than twice: before its
    first step, and after the last step of `USER_STEPS` its loop runs, `memory.retire`
    among them, and before the external backends, which run before the rewrite of the
    user's name on other writers' documents. A resumed saga whose steps are all completed
    moves both again."""

    class _Backend:
        def __init__(self, name: str) -> None:
            self.name = name

        async def delete_user_id(self, org: str, user_id: str) -> int:
            return 0  # nothing to erase

    calls, mark = _recorded_saga(monkeypatch)
    backends = [_Backend("langfuse"), _Backend("clickstack")]
    monkeypatch.setattr(h.erasure_backends, "all_backends", lambda: backends)
    await h._saga_user_id("org-a", "u1", completed=set(), row={})
    held_back = {DOCUMENT_PEOPLE_STEP, "authority_copy.forget"}
    looped = [n for n, _ in authority_steps(USER_STEPS) if n not in held_back]
    second = calls.index(mark, 1)
    assert calls[0] == mark and calls[1:second] == looped and "memory.retire" in looped
    after = ["langfuse.delete_user", "clickstack.delete_user", DOCUMENT_PEOPLE_STEP]
    assert calls[second + 1 : second + 4] == after
    assert [c for c in calls if isinstance(c, tuple)] == [mark, mark]

    steps = {c for c in calls if isinstance(c, str)}
    calls.clear()
    await h._saga_user_id("org-a", "u1", completed=steps, row={})
    assert calls == [mark, mark]


# ---------------------------------------------------------------------------
# a user erasure: a step that deletes a row a window lists under the row's own key
# deletes the cached answers and the precedents that list it
# ---------------------------------------------------------------------------

_CACHE = "loom.llm_response_cache"
_RECORD = "11111111-1111-4111-8111-111111111111"
_OTHER_RECORD = "22222222-2222-4222-8222-222222222222"
# (the step, the stamp and the bare step it runs in `graph_steps`, the keys its read answers)
_ROW_STEPS = [
    ("shared.tombstone", "tombstone_shared_by_user", "delete_shared_by_user", ["shared-k1"]),
    (
        "memory_chunks.tombstone",
        "tombstone_memory_chunks_by_user",
        "delete_memory_chunks_by_user",
        ["chunk:s1:3"],
    ),
    (
        "summaries.tombstone",
        "tombstone_summaries_by_user",
        "delete_summaries_by_user",
        ["entity_summary:acme", "summary:s1"],
    ),
    (
        "records.tombstone",
        "tombstone_records_by_user",
        "delete_records_by_user",
        [f"record:plans:{_RECORD}"],
    ),
]


def _recorded_step(
    monkeypatch: pytest.MonkeyPatch, name: str, stamp: str, bare: str
) -> tuple[list[Any], Callable[[_RecCH], Awaitable[int]]]:
    """The step `name` of `USER_STEPS` for u1 of org-a on recording stand-ins, and their
    log: "stamp" where the stamp `stamp` ran, which answers seven and refuses to run once
    a key was read; "keys" where the copies' keys were read, which are those the client
    answers; each delete on an answer table as (the step name it ran under, the table,
    its predicate, the keys it bound), counted as one row; and "rows" where the bare step
    `bare` ran, counted as five."""
    log: list[Any] = []

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        assert org == "org-a"
        log.append((erasure_mutations.current_saga()[1], table, scope_where, list(params["keys"])))
        return 1

    async def stamped(org: str, user_id: str, *, ch: Any) -> int:
        assert (org, user_id) == ("org-a", "u1")
        assert not ch.reads and "keys" not in log
        log.append("stamp")
        return 7

    async def rows(org: str, user_id: str, *, ch: Any) -> int:
        assert (org, user_id) == ("org-a", "u1")
        log.append("rows")
        return 5

    async def copy_keys(org: str, user_id: str, *, ch: Any) -> list[str]:
        log.append("keys")
        return list(ch.keys)

    monkeypatch.setattr(graph_steps, "delete_scoped", delete_scoped)
    monkeypatch.setattr(graph_steps, stamp, stamped)
    monkeypatch.setattr(graph_steps, bare, rows)
    monkeypatch.setattr(graph_steps, "user_copy_keys", copy_keys)
    step = dict(USER_STEPS)[name]

    async def run(ch: _RecCH) -> int:
        with erasure_mutations.step_scope(name):
            return await step("org-a", "u1", ch=ch)

    return log, run


@pytest.mark.parametrize("name, stamp, bare, keys", _ROW_STEPS, ids=[s[0] for s in _ROW_STEPS])
async def test_a_user_step_deletes_the_cached_answers_and_precedents_that_list_a_row_it_deletes(
    monkeypatch: pytest.MonkeyPatch, name: str, stamp: str, bare: str, keys: list[str]
) -> None:
    """Fails when a step of `USER_STEPS` that deletes a row a window lists under the
    row's own key deletes its rows alone, deletes the answers on one side of its rows
    only, sends its second pass under the first's step name, reads the keys of another
    table or user than `USER_HIT_KEYS` names, reads a key before it stamps its rows, or
    adds the stamp's count to its own."""
    log, run = _recorded_step(monkeypatch, name, stamp, bare)
    ch = _RecCH(keys=keys)
    assert await run(ch) == 9
    answers = [
        (_CACHE, erasure_predicates.WINDOW_KEYS_IN, keys),
        (_PRECEDENTS, erasure_predicates.PRECEDENT_KEYS_IN, keys),
    ]
    # the copies' reader is replaced by one that logs its read
    read = ["keys"] if name == "shared.tombstone" else []
    # the stamp, the keys, then the answers before the rows under the step's name, and
    # after them under a name of its own
    assert log == [
        "stamp",
        *read,
        *((name, *answer) for answer in answers),
        "rows",
        *((f"{name}#after", *answer) for answer in answers),
    ]
    # one read of the keys for each table of the step (the copies' reader is replaced)
    entries = erasure_predicates.USER_HIT_KEYS.get(name, ())
    assert bool(entries) == (name != "shared.tombstone")
    for (sql, params), (table, _, _) in zip(ch.reads, entries, strict=True):
        assert " AS keys FROM " + table + " WHERE org = {org:String} AND " in sql
        assert params == {"org": "org-a", "uid": "u1"}
    # no key: the stamp and the rows, and no statement on either answer table
    log.clear()
    assert await run(_RecCH()) == 5
    assert log == ["stamp", *read, "rows"]


async def test_a_user_step_sends_keys_longer_than_one_bound_field_a_slice_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a step that runs `delete_answers_listing` binds a key list longer than
    one bound field whole, leaves a key out of its slices, or sends a slice to one answer
    table or on one side of its rows only."""
    name = "memory_chunks.tombstone"
    log, run = _recorded_step(
        monkeypatch, name, "tombstone_memory_chunks_by_user", "delete_memory_chunks_by_user"
    )
    keys = [letter * 30_000 for letter in "abc"]
    assert len(format_bind_value(keys).encode()) > FIELD_BYTES
    # two slices on two tables in two passes, and the rows
    assert await run(_RecCH(keys=keys)) == 13
    answers = [
        (_CACHE, erasure_predicates.WINDOW_KEYS_IN),
        (_PRECEDENTS, erasure_predicates.PRECEDENT_KEYS_IN),
    ]
    assert log[0] == "stamp"
    middle = log.index("rows")
    for step, sent in ((name, log[1:middle]), (f"{name}#after", log[middle + 1 :])):
        # each slice on the cache, then on the precedents, under the pass's step name
        assert [entry[:3] for entry in sent] == [(step, *answer) for answer in answers] * 2
        slices = [part for *_, part in sent[::2]]
        assert [part for *_, part in sent[1::2]] == slices
        assert len(slices) == 2 and [key for part in slices for key in part] == keys
        assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in slices)


def _chunk_of(org: str, user_id: str, session_id: str) -> str:
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id,"
        " chunk_index, content_sha256, content, embedding_model)"
        f" VALUES ('{org}', 'a', 'ci', '{user_id}', '{session_id}', 3, repeat('c', 64), 'x', 'm')"
    )


def _digest_of(org: str, user_id: str, session_id: str) -> str:
    return (
        "INSERT INTO loom.session_summaries (org, namespace, agent, user_id, session_id,"
        f" summary_text, embedding_model) VALUES ('{org}', 'a', 'ci', '{user_id}',"
        f" '{session_id}', 'x', 'm')"
    )


def _entity_of(org: str, user_id: str, entity: str, *, tombstoned: bool = False) -> str:
    return (
        "INSERT INTO loom.entity_summaries (org, namespace, agent, user_id, entity,"
        f" summary_text, embedding_model, tombstoned_at) VALUES ('{org}', 'a', 'ci',"
        f" '{user_id}', '{entity}', 'x', 'm', {'now()' if tombstoned else 'NULL'})"
    )


def _record_of(
    org: str, user_id: str, record_id: str, schema_name: str, memory_key: str = ""
) -> str:
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name,"
        f" memory_key, user_id) VALUES ('{record_id}', '{org}', 'a',"
        f" '33333333-3333-4333-8333-333333333333', '{schema_name}', '{memory_key}', '{user_id}')"
    )


# (the row's marker, its org, the keys it lists): one cached answer and one precedent each
_LISTING = [
    ("a", "org-a", ["k1"]),
    ("b", "org-a", ["chunk:s1:3"]),
    ("c", "org-a", ["summary:s1"]),
    ("d", "org-a", ["entity_summary:acme"]),
    ("e", "org-a", [f"record:plans:{_RECORD}"]),
    ("f", "org-a", ["shared-k1"]),
    ("g", "org-a", ["observation:k1"]),
    ("h", "org-a", ["chunk:s2:3"]),
    ("i", "org-a", [f"record:plans:{_OTHER_RECORD}", "entity_summary:team"]),
    ("j", "org-b", ["chunk:s1:3"]),
    ("k", "org-a", [f"record:record:{_RECORD}"]),
    ("l", "org-a", []),
]


def _answers_listing(marker: str, org: str, keys: list[str]) -> tuple[str, str]:
    """A cached answer and a precedent that list `keys`. Each precedent takes a key of its
    own, so no merge folds two of them, and lists `keys` as its window or as its
    citations, by its marker."""
    column = "window_keys" if marker in "acegik" else "cited_keys"
    return (
        f"INSERT INTO {_CACHE} (model, key, org, namespace, stage, text, window_keys)"
        f" VALUES ('m', '{marker}', '{org}', 'a', 'ask_synthesize', 'x', {keys!r})",
        f"INSERT INTO {_PRECEDENTS} (org, namespace, precedent_key, question, answer,"
        f" {column}) VALUES ('{org}', 'a', repeat('{marker}', 64), '{marker}', 'x', {keys!r})",
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_keys_read_from_a_users_rows_select_the_answers_that_list_them(
    tmp_path: Path,
) -> None:
    """The key reads and the two deletes as real SQL. Fails when a key expression of
    `USER_HIT_KEYS` differs from the key its leg lists the row under, when a read answers
    a key of another user or org, when the entity summary read leaves out a tombstoned
    row's, when the listed keys lack the current-state observation of a key, or when
    `delete_answers_listing` skips one of the two tables, deletes an answer of another
    org or one that lists no key it was given."""
    from server.erasure.store import scope_reads

    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_records"),
        ddl("llm_response_cache"),
        ddl("memory_ask_precedents"),
        ddl_less_vector_codec("memory_chunks"),
        ddl_less_vector_codec("session_summaries"),
        ddl_less_vector_codec("entity_summaries"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, memory_key, version)"
        " VALUES ('org-a', 'a', 'ci', 'u1', 'k1', 1)",
        # of each table a row of u1, one of u2, and one of u1 in another org under a key
        # no row of u1 in org-a has; the chunks have no parent
        _chunk_of("org-a", "u1", "s1"),
        _chunk_of("org-a", "u2", "s2"),
        _chunk_of("org-b", "u1", "s2"),
        _digest_of("org-a", "u1", "s1"),
        _digest_of("org-a", "u2", "s2"),
        _digest_of("org-b", "u1", "s2"),
        # u1's entity summary is tombstoned: the read answers its key as any other
        _entity_of("org-a", "u1", "acme", tombstoned=True),
        _entity_of("org-a", "u2", "team"),
        _entity_of("org-b", "u1", "team"),
        # u1's records: under a memory key, under none, and under none with no schema name
        _record_of("org-a", "u1", _RECORD, "plans", "k1"),
        _record_of("org-a", "u1", _RECORD, "plans"),
        _record_of("org-a", "u1", _RECORD, ""),
        _record_of("org-a", "u2", _OTHER_RECORD, "plans"),
        _record_of("org-b", "u1", _OTHER_RECORD, "plans"),
        *(statement for row in _LISTING for statement in _answers_listing(*row)),
    )

    async def hit_keys(step: str) -> list[str]:
        return await scope_reads.user_hit_keys(step, "org-a", "u1", ch=ch)

    # each key as its leg builds it, for u1's rows of org-a alone
    chunks = await hit_keys("memory_chunks.tombstone")
    summaries = await hit_keys("summaries.tombstone")
    records = await hit_keys("records.tombstone")
    assert chunks == ["chunk:s1:3"]
    assert summaries == ["entity_summary:acme", "summary:s1"]
    assert records == ["k1", f"record:plans:{_RECORD}", f"record:record:{_RECORD}"]
    listed = await scope_reads.user_listed_keys("org-a", "u1", ch=ch)
    assert listed == ["k1", "observation:k1"]

    async def left() -> tuple[str, str]:
        cache = await ch.query_all(f"SELECT key AS k FROM {_CACHE} ORDER BY k")
        precedents = await ch.query_all(f"SELECT question AS k FROM {_PRECEDENTS} ORDER BY k")
        return "".join(r["k"] for r in cache), "".join(r["k"] for r in precedents)

    keys = [*chunks, *summaries, *records, "shared-k1"]
    assert await graph_steps.delete_answers_listing("org-a", keys, ch=ch) == 14
    # the observation of k1, u2's chunk and record, the other org's row and the empty one
    assert await left() == ("ghijl", "ghijl")
    assert await graph_steps.delete_answers_listing("org-a", keys, ch=ch) == 0
    # the keys the answer steps bind select the row that lists the observation
    assert await graph_steps.delete_answers_listing("org-a", listed, ch=ch) == 2
    assert await left() == ("hijl", "hijl")


# (the row's marker, its org, its namespace, the keys it lists, when it was stored): the
# times are read from the clock of the run, since the table drops a row a week old.
_AN_HOUR_AGO, _NOW = "now() - INTERVAL 1 HOUR", "now()"
_CACHED = [
    ("a", "org-a", "a", ["k1"], _AN_HOUR_AGO),
    ("b", "org-a", "a", [], _AN_HOUR_AGO),
    ("c", "org-a", "b", [], _AN_HOUR_AGO),
    ("d", "org-b", "a", [], _AN_HOUR_AGO),
    ("e", "org-a", "a", ["k2"], _AN_HOUR_AGO),
    ("f", "org-a", "a", [], _NOW),
]


def _cached(marker: str, org: str, namespace: str, keys: list[str], stored: str) -> str:
    return (
        f"INSERT INTO {_CACHE} (model, key, org, namespace, text, window_keys, created_at)"
        f" VALUES ('m', '{marker}', '{org}', '{namespace}', 'x', {keys!r}, {stored})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_user_step_and_its_census_select_the_orgs_cached_responses_that_list_no_key(
    tmp_path: Path,
) -> None:
    """The cache step of a user erasure and the census entry of its table as real SQL,
    for an erasure recorded half an hour before the run. Fails when the step leaves a
    cached response of the org that lists no key, whenever it was stored, or deletes one
    of another org or one that lists a key of another user; and when the census counts a
    response that lists no key stored after the recorded second, or counts none the step
    selects among those stored up to it."""
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("llm_response_cache"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, memory_key, version)"
        " VALUES ('org-a', 'a', 'ci', 'u1', 'k1', 1)",
        *(_cached(*row) for row in _CACHED),
    )
    entry = next(s for s in erasure_census._CENSUS if s.table == _CACHE)

    async def counted() -> int:
        row = await ch.query_one(
            f"SELECT count() AS n FROM {_CACHE} WHERE org = {{org:String}} AND {entry.user_pred}",
            {"org": "org-a", "uid": "u1", "recorded_at": erasure_mutations.recorded_at()},
        )
        return int(row["n"])

    async def left() -> str:
        rows = await ch.query_all(f"SELECT key AS k FROM {_CACHE} ORDER BY k")
        return "".join(r["k"] for r in rows)

    with erasure_mutations.recorded_scope(datetime.now(UTC) - timedelta(minutes=30)):
        # the one that lists k1 and the two of org-a that list none, stored by then
        assert await counted() == 3
        # those three and the one stored since
        assert await graph_steps.delete_llm_response_cache_by_user("org-a", "u1", ch=ch) == 4
        assert await left() == "de"
        assert await counted() == 0
        assert await graph_steps.delete_llm_response_cache_by_user("org-a", "u1", ch=ch) == 0


# ---------------------------------------------------------------------------
# a user erasure: a row step stamps its rows before it reads their keys
# ---------------------------------------------------------------------------

# The tables a row step deletes from and stamps no row of.
_NOT_STAMPED = (
    "loom.memory_record_fields",
    "loom.memory_record_conflicts",
    "loom.memory_record_versions",
    "loom.memory_embeddings",
    "loom.shared_versions",
)


def _mutations(commands: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, str, str, Any]]:
    """Each mutation of `commands` as (its table, its command up to the WHERE, its WHERE,
    its bound values), less the tag and the stamp's time, which a run again changes."""
    sent = []
    for sql, params in commands:
        head, _, rest = sql.partition(" WHERE (")
        where = rest.rsplit(") AND ({erasure_mutation_tag:String}", 1)[0]
        bound = {k: v for k, v in params.items() if k not in ("now", "erasure_mutation_tag")}
        sent.append((head.split()[2], head, where, bound))
    return sent


@pytest.mark.parametrize("name, stamp, bare, keys", _ROW_STEPS, ids=[s[0] for s in _ROW_STEPS])
async def test_a_row_steps_stamp_binds_the_predicate_and_the_slices_of_its_delete(
    name: str, stamp: str, bare: str, keys: list[str]
) -> None:
    """Fails when the stamp of a row step sets another column than `tombstoned_at`,
    selects other rows than the step's delete of the same table does (another predicate
    behind `org = {org:String} AND tombstoned_at IS NULL`, other bound values, a slice
    more or less: the chunk stamp without the summaries' slices), counts with `FINAL`, or
    sends a statement on a table the step deletes from without a stamp."""
    # one row answers every read: a (namespace, key) of the user and a summary of it
    row = {"namespace": "a", "memory_key": "k1", "ns": "a", "agent": "ci", "user_id": "-"}
    ch = _RecCH(rows=[{**row, "session_id": "-", "id": _RECORD}])
    stamped = await getattr(graph_steps, stamp)("org-a", "u1", ch=ch)
    stamps = _mutations(ch.commands)
    assert stamps and stamped == 3 * len(stamps)
    tables = {table for table, _, _ in erasure_predicates.USER_HIT_KEYS.get(name, ())}
    assert {table for table, *_ in stamps} == (tables or {"loom.shared"})
    for table, head, _, _ in stamps:
        assert head == f"ALTER TABLE {table} UPDATE tombstoned_at = {{now:DateTime}}"
    # one count for each stamp, of the stored rows
    assert len(ch.queries) == len(stamps) and not any("FINAL" in sql for sql, _ in ch.queries)
    sent = [sql for sql, _ in (*ch.reads, *ch.queries, *ch.commands)]
    assert not any(table in sql for sql in sent for table in _NOT_STAMPED)

    # the deletes the bare step sends on the same client, of the tables the stamp names
    ch.commands.clear()
    await getattr(graph_steps, bare)("org-a", "u1", ch=ch)
    deletes = [sent for sent in _mutations(ch.commands) if sent[0] in {t for t, *_ in stamps}]
    scope = "org = {org:String} AND "
    assert all(where.startswith(scope) for _, _, where, _ in deletes)
    assert [(table, where, bound) for table, _, where, bound in stamps] == [
        (table, f"{scope}tombstoned_at IS NULL AND {where.removeprefix(scope)}", bound)
        for table, _, where, bound in deletes
    ]


def _copy_of(org: str, user_id: str, key: str) -> str:
    return (
        "INSERT INTO loom.shared (org, namespace, memory_key, value, promoted_from, version)"
        f" VALUES ('{org}', 'a', '{key}', 'x', ['{org}/a/ci/{user_id}/-/k1'], 1)"
    )


# The rows of a user in a row step's tables as a leg of `memory.ask` reads them: (the
# table, the key a window lists a row under, the predicate of a user's rows).
_LEGS = {
    "shared.tombstone": (("loom.shared", "memory_key", erasure_predicates.PROMOTED_FROM_USER),),
    **{
        step: tuple((table, key, erasure_predicates.UID) for table, key, _ in entries)
        for step, entries in erasure_predicates.USER_HIT_KEYS.items()
    },
}
# By row step: the tables it runs on, and a row of u1 and one of u2 in each it stamps.
_STEP_ROWS = {
    "shared.tombstone": (
        ddl("memory"),
        ddl("memory_versions"),
        ddl("shared"),
        ddl_less_vector_codec("memory_embeddings"),
        _copy_of("org-a", "u1", "shared-k1"),
        _copy_of("org-a", "u2", "shared-k2"),
    ),
    "memory_chunks.tombstone": (
        ddl("memory"),
        ddl("memory_versions"),
        ddl_less_vector_codec("memory_chunks"),
        _chunk_of("org-a", "u1", "s1"),
        _chunk_of("org-a", "u2", "s2"),
    ),
    "summaries.tombstone": (
        ddl_less_vector_codec("session_summaries"),
        ddl_less_vector_codec("entity_summaries"),
        _digest_of("org-a", "u1", "s1"),
        _digest_of("org-a", "u2", "s2"),
        _entity_of("org-a", "u1", "acme"),
        _entity_of("org-a", "u2", "team"),
    ),
    "records.tombstone": (
        ddl("memory_records"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
        ddl("memory_record_versions"),
        _record_of("org-a", "u1", _RECORD, "plans"),
        _record_of("org-a", "u2", _OTHER_RECORD, "plans"),
    ),
}
# The keys of u2's rows above, by row step.
_OTHER_KEYS = {
    "shared.tombstone": ["shared-k2"],
    "memory_chunks.tombstone": ["chunk:s2:3"],
    "summaries.tombstone": ["entity_summary:team", "summary:s2"],
    "records.tombstone": [f"record:plans:{_OTHER_RECORD}"],
}


async def _served(ch: KeptCH, step: str, user_id: str) -> list[str]:
    """The keys of the rows of `user_id` a leg reads in the tables of `step`: the newest
    version of each row, unless it is stamped."""
    found: list[str] = []
    for table, key, user_rows in _LEGS[step]:
        rows = await ch.query_all(
            f"SELECT {key} AS k FROM {table} FINAL "
            f"WHERE org = {{org:String}} AND tombstoned_at IS NULL AND {user_rows}",
            {"org": "org-a", "uid": user_id},
        )
        found += [str(r["k"]) for r in rows]
    return sorted(found)


async def _stored(ch: KeptCH, step: str, user_id: str) -> int:
    """The rows of `user_id` stored in the tables of `step`, stamped or not."""
    total = 0
    for table, _, user_rows in _LEGS[step]:
        row = await ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {user_rows}",
            {"org": "org-a", "uid": user_id},
        )
        total += int(row["n"])
    return total


async def _answers_left(ch: KeptCH) -> tuple[str, str]:
    """The markers of the cached answers and of the precedents stored."""
    cache = await ch.query_all(f"SELECT key AS k FROM {_CACHE} ORDER BY k")
    precedents = await ch.query_all(f"SELECT question AS k FROM {_PRECEDENTS} ORDER BY k")
    return "".join(r["k"] for r in cache), "".join(r["k"] for r in precedents)


async def _run_step(name: str, ch: KeptCH) -> int:
    with erasure_mutations.step_scope(name):
        return await dict(USER_STEPS)[name]("org-a", "u1", ch=ch)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name, stamp, bare, keys", _ROW_STEPS, ids=[s[0] for s in _ROW_STEPS])
async def test_a_row_step_ended_after_its_rows_delete_and_run_again_leaves_no_answer_that_lists_a_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stamp: str,
    bare: str,
    keys: list[str],
) -> None:
    """The step as real SQL, ended behind its rows delete and run again. Between the
    first delete of the answers and the rows delete, a leg's read of u1's rows runs, and
    a cached answer and a precedent are stored that list each key it finds. Fails when
    the two answer tables then hold more than u2's pair, when a row of u1 is left, or
    when a row of u2 is stamped or deleted."""
    ch = KeptCH(
        tmp_path,
        ddl("llm_response_cache"),
        ddl("memory_ask_precedents"),
        *_STEP_ROWS[name],
        *_answers_listing("a", "org-a", keys),
        *_answers_listing("h", "org-a", _OTHER_KEYS[name]),
    )
    assert await _served(ch, name, "u1") == keys
    rows = getattr(graph_steps, bare)

    async def read_then_deleted(org: str, user_id: str, *, ch: KeptCH) -> int:
        if found := await _served(ch, name, user_id):
            for statement in _answers_listing("y", org, found):
                await ch.execute(statement)
        await rows(org, user_id, ch=ch)
        raise RuntimeError("ended")

    with monkeypatch.context() as replaced:
        replaced.setattr(graph_steps, bare, read_then_deleted)
        with pytest.raises(RuntimeError, match="ended"):
            await _run_step(name, ch)
    assert await _run_step(name, ch) == 0
    assert await _answers_left(ch) == ("h", "h")
    assert await _stored(ch, name, "u1") == 0
    assert await _served(ch, name, "u2") == _OTHER_KEYS[name]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_row_step_run_again_reads_the_keys_of_its_stamped_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chunk step as real SQL, ended before its rows delete, behind a cached answer
    and a precedent stored that list u1's chunk, and run again. Fails when the run again
    leaves out the key of a row an earlier run stamped, so the stored pair or the chunk
    stays, or when it deletes u2's pair."""
    name = "memory_chunks.tombstone"
    ch = KeptCH(
        tmp_path,
        ddl("llm_response_cache"),
        ddl("memory_ask_precedents"),
        *_STEP_ROWS[name],
        *_answers_listing("h", "org-a", _OTHER_KEYS[name]),
    )

    async def stored_then_ended(org: str, user_id: str, *, ch: KeptCH) -> int:
        for statement in _answers_listing("y", org, ["chunk:s1:3"]):
            await ch.execute(statement)
        raise RuntimeError("ended")

    with monkeypatch.context() as replaced:
        replaced.setattr(graph_steps, "delete_memory_chunks_by_user", stored_then_ended)
        with pytest.raises(RuntimeError, match="ended"):
            await _run_step(name, ch)
    # u1's chunk is stored, stamped, and no leg reads it
    assert await _stored(ch, name, "u1") == 1 and await _served(ch, name, "u1") == []
    assert await _answers_left(ch) == ("hy", "hy")
    # the chunk and the two answers that list it
    assert await _run_step(name, ch) == 3
    assert await _answers_left(ch) == ("h", "h")
    assert await _stored(ch, name, "u1") == 0
    assert await _served(ch, name, "u2") == _OTHER_KEYS[name]
