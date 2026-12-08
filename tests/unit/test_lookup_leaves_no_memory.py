"""A lookup leaves no memory of itself. Loom's own tools are
self-referential under the plugin-installed name too; the digest descent
never serves a raw observation; a fact that names an existing key is the
assistant recalling that memory and is dropped before the write."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime
from types import SimpleNamespace

import pytest

import server.memory.app.pipeline as mp
from server.memory.app import pipeline_state as pipeline_state
from server.memory.domain import recall_echoes as echoes
from server.memory.domain.observation_tags import is_self_referential


def test_plugin_installed_loom_tools_are_self_referential() -> None:
    for t in (
        "mcp__plugin_loom_loom__loom_search",
        "mcp__plugin_loom_loom__loom_memory_set",
        "mcp__plugin_loom_loom__loom_code_symbol",
        "mcp__loom__loom_search",
    ):
        assert is_self_referential(t), t
    assert not is_self_referential("mcp__plugin_github_github__create_issue")


def test_digest_descent_never_serves_a_raw_observation() -> None:
    from server.memory.app.search.sql import _digest_descent_where

    class _In:
        agent = ""
        run_id = ""
        tags = None

    where = _digest_descent_where(_In(), {})
    assert "NOT startsWith(memory_key, 'obs:')" in where


def test_key_tokens_find_key_shaped_words_only() -> None:
    text = "You live in Ujjain, saved in Loom as `where_i_live` on 2026-09-19 (#fav_place); see sre/case too"
    assert echoes.key_tokens(text) == ["where_i_live", "fav_place"]
    assert echoes.key_tokens("User lives in Indore.") == []
    assert echoes.key_tokens("a_b is short; snake_case_key counts") == ["snake_case_key"]


def test_recall_echoes_name_existing_keys_but_not_their_own_rewrite() -> None:
    facts = [
        {
            "key": "user_home_location",
            "value": "User lives in Ujjain, saved in Loom as `where_i_live`.",
        },
        {"key": "user_city", "value": "User lives in Indore."},
        {"key": "where_i_live", "value": "indore (was where_i_live: ujjain)"},
        {"key": "note", "value": "mentions unknown_key_here only"},
    ]
    assert echoes.recall_echoes(facts, {"where_i_live", "fav_place"}) == [0]


def test_step_drops_echoes_and_counts_them(monkeypatch: pytest.MonkeyPatch) -> None:
    state = pipeline_state.WorkflowState(
        org="clickhouse",
        namespace="jdoe",
        agent="claude-code",
        user_id="-",
        session_id="s",
        run_id="",
    )
    state.existing_memories = [{"memory_key": "where_i_live", "content_sha256": "x"}]
    state.extracted_facts = [
        {
            "key": "user_home_location",
            "value": "User lives in Ujjain, saved in Loom as `where_i_live`.",
        },
        {"key": "user_city", "value": "User lives in Indore."},
    ]

    async def _no_lookup(state_, tokens):  # the fetched neighbours already name the key
        return {t for t in tokens if t == "where_i_live"}

    monkeypatch.setattr(mp, "_existing_keys_named", _no_lookup)
    out = asyncio.run(mp._step_drop_recall_echoes(state, {}))
    assert [f["key"] for f in out.extracted_facts] == ["user_city"]
    assert out.skipped_recall_echo == 1


def test_step_is_in_the_default_pipeline_before_dedup_and_write() -> None:
    ids = [s.step_id for s in mp.DEFAULT_PIPELINE]
    assert (
        ids.index("loom.llm_extract")
        < ids.index("loom.drop_recall_echoes")
        < ids.index("loom.hash_dedup")
    )
    assert "loom.drop_recall_echoes" in mp.registered_step_ids()
    assert "skipped_recall_echo" in inspect.getsource(mp._step_drop_recall_echoes)


def test_only_the_served_value_under_the_served_keys_subject_words_is_an_echo() -> None:
    """Revision 1: the operator's exit wrote `user_coffee_type` = "User's coffee
    type is Espresso." after the reply said "saved under `coffee_type`"."""
    assert (
        echoes.key_words("user_coffee_type")
        == {"coffee", "type"}
        == echoes.key_words("coffee_type")
    )
    facts = [
        {"key": "user_coffee_type", "value": "User's coffee type is Espresso."},
        {"key": "coffee_type", "value": "espresso"},  # the key's own rewrite stays
        {
            "key": "coffee_grinder_brand",
            "value": "Baratza",
        },  # shares a word, not the subject
        {"key": "user_home_location", "value": "User lives in Indore."},
        # a key that adds a word to a served key names another attribute
        {"key": "user_mom_coffee_type", "value": "User's coffee type is espresso."},
        # the same subject words over a value that changes or adds anything are a claim
        {"key": "my_coffee_type", "value": "User switched to filter coffee."},
        {"key": "my_coffee_type", "value": "No longer espresso, filter now."},
        {"key": "the_coffee_type", "value": "User drinks espresso, double shot, oat milk."},
        # a validity window says when, which the value does not
        {"key": "users_coffee_type", "value": "espresso", "valid_to": "2026-10-01"},
    ]
    existing = {"coffee_type", "where_i_live"}
    served = {"coffee_type": "espresso", "where_i_live": "indore"}
    assert echoes.same_subject(facts, sorted(existing)) == ["coffee_type"]
    assert echoes.recall_echoes(facts, existing, served=served) == [0]
    assert echoes.recall_echoes(facts, existing) == [], "a key whose value was not read is no echo"
    assert echoes.recall_echoes(facts, existing, served={"coffee_type": ""}) == []


@pytest.mark.parametrize(
    ("stored", "value", "echo"),
    [
        ("5", "User's team grew from 5 to 8.", False),
        ("5", "The team size is 5.", True),
        ("no", "No, the team uses pagers now.", False),
        ("эспрессо, 2 чашки", "Пользователь пьёт фильтр-кофе, 2 чашки в день", False),
        ("эспрессо", "Team size: Эспрессо", True),
        ("User does not drink coffee", "User does drink coffee", False),
    ],
)
def test_a_value_is_an_echo_only_as_the_stored_words_in_a_row(
    stored: str, value: str, echo: bool
) -> None:
    facts = [{"key": "user_team_size", "value": value}]
    hits = echoes.recall_echoes(facts, {"team_size"}, served={"team_size": stored})
    assert hits == ([0] if echo else [])


def test_step_reads_the_keys_the_session_named(monkeypatch: pytest.MonkeyPatch) -> None:
    state = pipeline_state.WorkflowState(
        org="clickhouse",
        namespace="jdoe",
        agent="claude-code",
        user_id="-",
        session_id="s",
        run_id="",
    )
    state.messages = [
        {"role": "user", "content": "what is my coffe type?"},
        {
            "role": "assistant",
            "content": "Espresso. Saved in Loom under the key `coffee_type` on 2026-09-19.",
        },
    ]
    state.extracted_facts = [
        {"key": "user_coffee_type", "value": "User's coffee type is Espresso."},
        {"key": "user_city", "value": "User lives in Indore."},
        {"key": "my_coffee_type", "value": "User switched to filter coffee."},
    ]

    async def _lookup(state_, tokens):
        assert "coffee_type" in tokens, tokens
        return {t for t in tokens if t == "coffee_type"}

    async def _values(state_, keys):
        assert keys == ["coffee_type"], keys
        return {"coffee_type": "espresso"}

    monkeypatch.setattr(mp, "_existing_keys_named", _lookup)
    monkeypatch.setattr(mp, "_served_values", _values)
    out = asyncio.run(mp._step_drop_recall_echoes(state, {}))
    assert [f["key"] for f in out.extracted_facts] == ["user_city", "my_coffee_type"]
    assert out.skipped_recall_echo == 1


def test_served_keys_count_as_named_even_when_the_text_never_said_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Codex session that answers "Espresso." without naming the key still
    has `coffee_type` served to it; the hooks pass that in."""
    state = pipeline_state.WorkflowState(
        org="clickhouse",
        namespace="jdoe",
        agent="codex",
        user_id="-",
        session_id="s",
        run_id="",
        recalled_keys=["coffee_type"],
    )
    state.messages = [
        {"role": "user", "content": "what is my coffee type?"},
        {"role": "assistant", "content": "Espresso."},
    ]
    state.extracted_facts = [
        {"key": "user_coffee_type", "value": "User's coffee type is Espresso."},
        {"key": "user_city", "value": "User lives in Indore."},
    ]

    async def _lookup(state_, tokens):
        assert "coffee_type" in tokens
        return {t for t in tokens if t == "coffee_type"}

    async def _values(state_, keys):
        assert keys == ["coffee_type"], keys
        return {"coffee_type": "espresso"}

    monkeypatch.setattr(mp, "_existing_keys_named", _lookup)
    monkeypatch.setattr(mp, "_served_values", _values)
    out = asyncio.run(mp._step_drop_recall_echoes(state, {}))
    assert [f["key"] for f in out.extracted_facts] == ["user_city"]
    assert out.skipped_recall_echo == 1


def _row(key: str, value: object, **over: object) -> SimpleNamespace:
    row = {"tombstoned_at": None, "status": "active", "expires_at": None, "valid_to": None}
    return SimpleNamespace(memory_key=key, value=value, **{**row, **over})


def test_the_value_read_takes_the_served_unended_row_of_any_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.store as memory_repo

    state = pipeline_state.WorkflowState(
        org="clickhouse", namespace="jdoe", agent="claude-code", user_id="u1", session_id="s"
    )
    asked: list[tuple[object, list[str]]] = []

    async def _rows(identity, keys, *, scope):
        asked.append((identity, keys))
        return [
            _row("coffee_type", "espresso"),
            _row("tea_type", "green", valid_to=datetime(2999, 1, 1)),
            _row("old_type", "x", status="superseded"),
        ]

    monkeypatch.setattr(memory_repo, "get_many_by_keys", _rows)
    keys = ["coffee_type", "tea_type", "old_type"]
    assert asyncio.run(mp._served_values(state, keys)) == {"coffee_type": "espresso"}
    ((identity, sent),) = asked
    assert (identity.agent, identity.user_id, identity.session_id) == ("claude-code", "u1", "*")
    assert sent == keys
    assert asyncio.run(mp._served_values(state, [])) == {}
    assert len(asked) == 1, "no key, no read"

    async def _fails(identity, keys, *, scope):
        raise TimeoutError("slow")

    monkeypatch.setattr(memory_repo, "get_many_by_keys", _fails)
    assert asyncio.run(mp._served_values(state, keys)) == {}


def test_the_key_lookup_confirms_the_served_keys_first(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.core.ch as ch

    state = pipeline_state.WorkflowState(
        org="clickhouse",
        namespace="jdoe",
        agent="claude-code",
        user_id="-",
        session_id="s",
        recalled_keys=["zz_served_key"],
    )
    state.existing_memories = [{"memory_key": "coffee_type", "content_sha256": "x"}]
    sent: list[list[str]] = []

    class _Client:
        async def query_all(self, sql: str, params: dict[str, object]) -> list[dict[str, str]]:
            sent.append(list(params["keys"]))  # type: ignore[call-overload]
            return [{"memory_key": "zz_served_key"}]

    monkeypatch.setattr(ch, "get_client", lambda: _Client())
    named = {f"aa_ident_{i}" for i in range(80)} | {"zz_served_key", "coffee_type"}
    assert asyncio.run(mp._existing_keys_named(state, named)) == {"coffee_type", "zz_served_key"}
    ((keys,),) = [sent]
    assert len(keys) == 64 and keys[0] == "zz_served_key"


def test_set_from_messages_carries_recalled_keys_into_the_state() -> None:
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    inp = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="codex",
        messages=[{"role": "user", "content": "hi"}],
        recalled_keys=["coffee_type"],
    )
    assert inp.recalled_keys == ["coffee_type"]
    pins = inspect.getsource(
        __import__("server.memory.app.extract.handler", fromlist=["x"])._extract_request_pins
    )
    assert '"recalled_keys": list(getattr(input, "recalled_keys", None) or [])' in pins
