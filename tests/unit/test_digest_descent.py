"""Digest-anchored expansion and the recent-turns block:
the pure parts — which sessions descend, the switch precedence, how the
caller's turns render, and the request models."""

from __future__ import annotations

from types import SimpleNamespace

from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask.context_blocks import recent_turns_block
from server.memory.app.search.digest_descent import descent_targets, digest_descent_enabled


def _hit(key: str, source: str, cos: float, ns: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        memory_key=key,
        source=source,
        namespace=ns,
        rank_score=cos,
        score_components={"summary_cosine": cos} if source == "summary" else {"semantic": cos},
    )


def test_descent_targets_are_the_top_m_digest_sessions() -> None:
    hits = [
        _hit("fact_a", "fact", 0.9),
        _hit("summary:s-low", "summary", 0.40),
        _hit("summary:s-high", "summary", 0.80, ns="other"),
        _hit("summary:s-mid", "summary", 0.60),
        _hit("summary:s-high", "summary", 0.79),  # same session, other agent's row
        _hit("summary:-", "summary", 0.99),  # the identity sentinel is not a session
        _hit("entity_summary:x", "entity_summary", 0.95),
    ]
    # a session is (namespace, id): the same id under two namespaces is two
    assert descent_targets(hits, top_m=2, default_namespace="ns") == [
        ("other", "s-high"),
        ("ns", "s-high"),
    ]
    assert descent_targets(hits, top_m=10, default_namespace="ns") == [
        ("other", "s-high"),
        ("ns", "s-high"),
        ("ns", "s-mid"),
        ("ns", "s-low"),
    ]
    assert descent_targets([_hit("fact_a", "fact", 0.9)], top_m=3, default_namespace="ns") == []
    assert descent_targets(hits, top_m=0, default_namespace="ns") == []


def test_descent_is_on_unless_the_request_turns_it_off() -> None:
    assert digest_descent_enabled(SimpleNamespace(digest_descent=None)) is True
    assert digest_descent_enabled(SimpleNamespace(digest_descent=True)) is True
    assert digest_descent_enabled(SimpleNamespace(digest_descent=False)) is False


def test_recent_turns_block_renders_bounded_newest_last() -> None:
    assert recent_turns_block([]) == ""
    assert recent_turns_block([{"role": "user", "content": "   "}]) == ""
    block = recent_turns_block(
        [
            {
                "role": "user",
                "name": "Caroline",
                "content": "Did she like the plan?",
                "timestamp": "2026-09-12T10:00:00",
            },
            {"role": "assistant", "content": "She said it needed a smaller first step."},
        ]
    )
    lines = block.split("\n")
    assert lines[0].startswith("RECENT TURNS")
    # each turn's head, then its words between a memory's markers
    assert lines[1].startswith("[user Caroline @ 2026-09-12T10:00:00] <<memory recent_turn ")
    assert lines[2] == "Did she like the plan?"
    assert lines[4].startswith("[assistant] <<memory recent_turn ")
    assert lines[5] == "She said it needed a smaller first step."
    assert lines[3] == lines[6] and lines[3].startswith("<</memory ")
    # one long turn is clipped; many turns drop the oldest first
    long = recent_turns_block([{"role": "user", "content": "x" * 5000}])
    assert len(long) < 1700 and "…[truncated]\n<</memory " in long
    many = recent_turns_block(
        [{"role": "user", "content": f"turn {i} " + "y" * 900} for i in range(60)]
    )
    assert "turn 59 " in many and "turn 0 " not in many
    assert len(many) <= 12000 + 80


def test_request_models_carry_the_new_fields() -> None:
    ask = MemoryAskInput(
        org="o",
        namespace="n",
        agent="*",
        query="and what did she say about that?",
        recent_messages=[{"role": "user", "content": "We talked about the plan."}],
        digest_descent=True,
    )
    assert ask.recent_messages[0].content == "We talked about the plan."
    assert ask.digest_descent is True
    assert MemoryAskInput(org="o", namespace="n", agent="*", query="q").recent_messages == []
    assert MemorySearchInput(org="o", namespace="n", agent="*", query="q").digest_descent is None


def test_presupposition_rule_switch_and_field() -> None:
    # The request field is None by default and the note exists.
    from server.memory.app.ask.prompts import _PRESUPPOSITION_NOTE

    ask = MemoryAskInput(org="o", namespace="n", agent="*", query="q")
    assert ask.presupposition_rule is None
    assert (
        MemoryAskInput(
            org="o", namespace="n", agent="*", query="q", presupposition_rule=False
        ).presupposition_rule
        is False
    )
    assert "PRESUPPOSES" in _PRESUPPOSITION_NOTE and "FIRST sentence" in _PRESUPPOSITION_NOTE
    assert "do not lead with a value" in _PRESUPPOSITION_NOTE


def test_set_questions_are_detected_and_single_facts_are_not() -> None:
    from server.memory.domain.synth_policy import is_set_question

    for q in (
        "What books has Melanie read?",
        "Which places or events have John and James planned to meet at?",
        "Who has written notes of gratitude to Maria?",
        "What desserts has Maria made?",
        "What martial arts has John done?",
        "What kinds of activities has Caroline participated in?",
        "What are the symbols that are important to Caroline?",
        "Which of the tests failed last night?",
    ):
        assert is_set_question(q), q
    for q in (
        "Where did Caroline move from 4 years ago?",
        "What is Melanie's dog's name?",
        "When did Melanie run a charity race?",
        "How old is Xu Jia?",
        "Did Caroline make the black and white bowl?",
    ):
        assert not is_set_question(q), q
    assert MemoryAskInput(org="o", namespace="n", agent="*", query="q").set_window is None


async def test_a_descended_row_carries_its_version_and_class(monkeypatch) -> None:
    # the folds pick a writer's newest row of a key by version; a row that stores no class
    # is fenced as copied text
    import server.core.ch as ch_mod
    from server.memory.app.search.digest_descent import _run_digest_descent

    row = {
        "memory_key": "k",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "version": 9,
        "status": "conflicted",
    }

    class _CH:
        async def query_all(self, sql, params=None):
            return [row]

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    digest = SimpleNamespace(
        namespace="n",
        memory_key="summary:s1",
        source="summary",
        rank_score=0.9,
        score_components={"summary_cosine": 0.9},
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", agent="a", query="q"),
        all_hits=[digest],
        actual_work={},
        query_vec=[0.1],
        embedder=SimpleNamespace(model_name="m"),
        type_scope=None,
    )
    await _run_digest_descent(ctx)
    assert [(h.version, h.source_class, h.verified, h.status) for h in ctx.all_hits[1:]] == [
        (9, "imported", False, "conflicted")
    ]


async def test_a_descended_row_without_dates_is_served_undated(monkeypatch) -> None:
    # the statement reads a missing date as the epoch
    import server.core.ch as ch_mod
    from server.memory.app.search.digest_descent import _run_digest_descent

    row = {"agent": "a", "user_id": "u", "session_id": "s1"}

    def _row(key: str, day: str) -> dict[str, str]:
        return {**row, "memory_key": key, "temporal_anchor": day, "valid_at": day}

    class _CH:
        async def query_all(self, sql, params=None):
            return [_row("k1", "1970-01-01 00:00:00"), _row("k2", "2023-03-01 00:00:00")]

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", agent="a", query="q"),
        all_hits=[_hit("summary:s1", "summary", 0.9, "n")],
        actual_work={},
        query_vec=[0.1],
        embedder=SimpleNamespace(model_name="m"),
        type_scope=None,
    )
    await _run_digest_descent(ctx)
    assert [(h.temporal_anchor, h.valid_at) for h in ctx.all_hits[1:]] == [
        ("", ""),
        ("2023-03-01 00:00:00", "2023-03-01 00:00:00"),
    ]


async def test_descent_skips_a_promoted_row_already_pooled(monkeypatch) -> None:
    # under shared scope a set chunk's hit names the key's promoted row (test_fold_set_chunks)
    import server.core.ch as ch_mod
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.search.digest_descent import _run_digest_descent

    row = {"memory_key": "k", "agent": "_shared", "user_id": "-", "session_id": "-"}

    class _CH:
        async def query_all(self, sql, params=None):
            return [row]

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    digest = SimpleNamespace(
        namespace="n",
        memory_key="summary:s1",
        source="summary",
        rank_score=0.9,
        score_components={"summary_cosine": 0.9},
    )
    passage = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="the passage",
        distance=0.2,
        similarity=0.8,
        namespace="n",
    )
    passage._row_identity = ("_shared", "-", "-")
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", agent="a", query="q", scope="shared"),
        all_hits=[digest, passage],
        actual_work={},
        query_vec=[0.1],
        embedder=SimpleNamespace(model_name="m"),
        type_scope=None,
    )
    await _run_digest_descent(ctx)
    assert ctx.all_hits == [digest, passage]
