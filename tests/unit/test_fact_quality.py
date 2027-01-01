"""Loom_search and context.pack return real facts, not junk.

The junk classes (`server/memory/domain/fact_quality.py`) on labeled rows and on
held-out real rows, the pool filter (restatements, question
echoes, facts ahead of their transcript), the pool widening, and the MCP
precision floor / chunk cap in `answer_first`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.memory.api.models_apply import ApplyRow, MemoryApplyOutput
from server.memory.app.loom_search import answer_first as af
from server.memory.app.search.evidence import _dedup_redundant_chunks
from server.memory.domain import fact_quality as fq
from tests.unit._search_plan import held_back_text

# ── junk_class: one labeled row per class ─────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "value", "kw", "want"),
    [
        (
            "event:5fffc9e422629734",
            "Step 2/5 · After Bash `command=sed -n '1001,2000p' MergeTreeData.cpp`",
            {"tags": ["event", "from_observation", "tool:Bash"]},
            "transcript",
        ),
        ("otel_fix_probe", "phase1 recheck 150930 — existing key => updated", {}, "probe"),
        (
            "otel_outcome_probe_b",
            "Second write to the same key with different content, should count as updated.",
            {},
            "probe",
        ),
        (
            "bulk_probe_new_142554",
            "A brand new key that has never been written before.",
            {},
            "probe",
        ),
        ("what_i_test", "random stuff", {}, "probe"),
        (
            "reflection:gm-r1",
            '{"run_id": "gm-r1", "goal": "review the parser change"}',
            {"memory_type": "reflection"},
            "procedure",
        ),
        (
            "procedure_read_and_analyze_mergetreedata_cpp",
            '{"graph": {"edges": []}}',
            {"memory_type": "procedural"},
            "procedure",
        ),
        (
            "user_loom_status",
            "User ran the client-side doctor for Loom and found every line passes.",
            {},
            "narration",
        ),
        (
            "user_merge_tree_data_cpp_summary",
            "User read and summarized the file src/Storages/MergeTree/MergeTreeData.cpp.",
            {},
            "narration",
        ),
        (
            "user_skill_base_directory",
            "User's base directory for the skill is /Users/l/.claude/plugins/cache/loom/skills/x.",
            {},
            "code_location",
        ),
        (
            "merge_tree_data_methods_count",
            "There are roughly 290 methods in about 14.8k lines.",
            {},
            "code_location",
        ),
        (
            "avery_loom_code_plugin",
            "Avery is using the loom-code plugin to answer questions about a loom-indexed codebase.",
            {},
            "tool_doc",
        ),
        (
            "user_memory_set_failure",
            "User's one failed memory.set this morning was due to the namespace bug.",
            {},
            "session_status",
        ),
        (
            "reporting_window",
            "The reporting window for this run is from 2026-09-14 to 2026-09-21 (UTC).",
            {},
            "session_status",
        ),
    ],
)
def test_junk_class_names_each_labeled_class(key, value, kw, want):
    assert fq.junk_class(key, value, **kw) == want


@pytest.mark.parametrize(
    ("key", "value", "kw"),
    [
        # real rows from a coding namespace
        ("coffee_type", '"espresso"', {}),
        ("fav_place", "mountain", {}),
        (
            "deploy_note_1",
            "The deployment pipeline builds the Docker image and restarts the loom server container.",
            {},
        ),
        # an ops probe row (adjudicated real): a probe key with a long value
        (
            "ops/probe/memory-set-after-incident-2026-09-20",
            "After the 09-20 memory_embeddings outage a memory.set probe landed a row in 1.2 s; "
            "merges resumed once the text skip index was excluded from materialization on merge.",
            {},
        ),
        # a mined fix recipe is prose knowledge, not a session procedure
        ("procedure_fr_3fa9c2", "Rebuild the image, then restart", {"memory_type": "procedural"}),
        # held-out rows from other namespaces: they cite path:line and start with a finding
        (
            "finding_h_pr113877_001",
            "Codec-only MODIFY COLUMN validated against pre-ALTER type; see "
            "src/Storages/AlterCommands.cpp:1402",
            {},
        ),
        (
            "lesson_a68666d234fe7f49",
            "COVERAGE_GAP: `ColumnDecimal::hasOnlyTypeDefaults` decides column omission with no test.",
            {},
        ),
        (
            "sre/pr-review/deploy-app/41788",
            "PR 41788 uses a 45-minute Hydra provisioning recommendation window and always "
            "registers provisioning-max.",
            {},
        ),
    ],
)
def test_junk_class_keeps_real_rows(key, value, kw):
    assert fq.junk_class(key, value, **kw) is None


@pytest.mark.parametrize(
    ("text", "coding_class"),
    [
        ("User opened a bakery downtown in March.", "narration"),
        ("The user ran a half marathon in Boston in April.", "narration"),
        ("User found a tumor in March.", "narration"),
        ("User is currently training for a marathon.", "session_status"),
        ("User is trying to get pregnant.", "session_status"),
    ],
)
def test_what_a_person_did_is_junk_only_on_a_coding_row(text, coding_class):
    for tags in (None, [], ["source_role:user"]):
        assert fq.junk_class("k", text, tags=tags) is None
    for tags in (
        ["source:claude-code"],
        ["source:Codex-CLI"],
        ["crystallized", "from_observation"],
    ):
        assert fq.junk_class("k", text, tags=tags) == coding_class


def test_a_status_on_a_chat_row_is_junk_only_when_it_names_work():
    assert fq.junk_class("k", "User is currently testing server/main.py.") == "session_status"
    assert fq.junk_class("k", "User is currently debugging the merge scheduler.") is None


# ── the pool filter ──────────────────────────────────────────────────────────


def _hit(key, text, *, source="fact", sim=0.5, rank=0.5):
    return SimpleNamespace(
        memory_key=key,
        content_excerpt=text,
        source=source,
        similarity=sim,
        rank_score=rank,
        score_components={},
        tags=None,
        memory_type="semantic",
    )


def test_content_words_split_digits_from_letters():
    assert fq.content_words("User's editor font size is 13pt") == fq.content_words(
        "editor font size 13 pt"
    )


def test_restatement_of_a_higher_ranked_fact_leaves():
    hits = [
        _hit("user_coffee_type", "User's coffee type is espresso", rank=0.9),
        _hit("coffee_type", "espresso", rank=0.8),
        _hit("fav_place", "mountain", rank=0.7),
    ]
    kept, dropped = fq.drop_junk_and_restatements(hits)
    assert [h.memory_key for h in kept] == ["user_coffee_type", "fav_place"]
    assert dropped["restatement"] == 1


@pytest.mark.parametrize(
    "idea",
    [
        {"_row_tags": ("decision:proposed",)},
        # The type of the passage it shows: the row is the assistant's own preference.
        {"_row_tags": ("source:codex", "source_role:assistant"), "_chunk_typed": True},
        {"_row_identity": ("_shared", "-", "-")},  # a promoted copy: it holds no tags
    ],
    ids=["proposed", "passage", "promoted-copy"],
)
def test_a_fact_a_pack_drops_later_stands_for_no_other(idea):
    """Fails when the idea takes the decided fact with it out of a pack. A decided fact
    still stands for the idea that restates it."""
    floated = _hit("idea", "Cache CI in Redis", rank=0.9)
    vars(floated).update(idea)
    decided = _hit("decided", "Cache CI in Redis with a one-day TTL", rank=0.8)
    kept, _ = fq.drop_junk_and_restatements([floated, decided], settled_only=True)
    assert kept == [floated, decided]
    kept, dropped = fq.drop_junk_and_restatements([decided, floated], settled_only=True)
    assert kept == [decided] and dropped == {"restatement": 1}
    # An explicit search serves the idea, which says it all.
    kept, _ = fq.drop_junk_and_restatements([floated, decided])
    assert kept == [floated]


def test_a_fact_a_pack_drops_later_takes_no_evidence_with_it():
    """Fails when a digest or a passage that holds an idea's words leaves a pack with it."""
    floated = _hit("idea", "Cache CI in Redis", rank=0.9)
    floated._row_tags = ("decision:proposed",)
    told = "Cache CI in Redis with a one-day TTL, the team agreed"
    evidence = [
        _hit("summary:s1", told, source="summary", rank=0.8),
        _hit("chunk:s2:1", told, source="chunk", rank=0.7),
    ]
    kept, _ = fq.drop_junk_and_restatements([floated, *evidence], settled_only=True)
    assert kept == [floated, *evidence]
    # An explicit search serves the idea, which says it.
    kept, dropped = fq.drop_junk_and_restatements([floated, *evidence])
    assert kept[0] is floated and len(kept) == 1 and dropped["restated_evidence"] == 2


def test_a_fact_a_pack_drops_later_takes_no_passage_with_it():
    """Fails when the passage ranked behind an idea of the same words leaves a pack's pool
    before the pack drops the idea."""
    said = "The team moves the nightly billing export job to the new Kubernetes cluster"
    floated = _hit("idea", said, rank=0.9)
    floated._row_tags = ("decision:proposed",)
    passage = _hit("chunk:s2:1", said, source="chunk", rank=0.8)
    assert _dedup_redundant_chunks([floated, passage], settled_only=True) == [floated, passage]
    # An explicit search serves the idea, and a decided fact stands for the passage.
    assert _dedup_redundant_chunks([floated, passage]) == [floated]
    floated._row_tags = ()
    assert _dedup_redundant_chunks([floated, passage], settled_only=True) == [floated]


def test_junk_facts_and_question_echo_chunks_leave():
    hits = [
        _hit("what_i_test", "random stuff", rank=0.95),
        _hit("chunk:1", "[user @ 2026-09-24] which coffee do I drink?", source="chunk", rank=0.9),
        _hit("user_coffee_type", "User's coffee type is espresso", rank=0.6),
    ]
    kept, dropped = fq.drop_junk_and_restatements(hits)
    assert [h.memory_key for h in kept] == ["user_coffee_type"]
    assert dropped["probe"] == 1 and dropped["question_echo"] == 1


_HINT_ROW = {"tags": ["hint", "from_observation"], "source_trace": "observe.extract:hint"}
_ENV_HINT = "Project checkout: use /opt/venvs/3.10 Python\n- The default python has no pytest."


@pytest.mark.parametrize(
    "value",
    [
        "pytest notes\n- command 'pytest' was not found; run /opt/venvs/3.10/bin/pytest",
        "Test environment\n- 12 tests failed under 3.8; the 3.10 virtualenv passes them",
        "Where things are\n- `is_generator` is defined in src/pkg/nodes.py:667",
    ],
)
def test_a_hint_note_is_no_junk_class(value):
    # A pitfall bullet reads as a tool outcome or a code location in a one-claim fact.
    assert fq.junk_class("hint:aa", value, **_HINT_ROW) is None


@pytest.mark.parametrize("hint_first", [True, False])
def test_a_hint_note_and_a_fact_never_restate_each_other(hint_first):
    hint = _hit("hint:aa", _ENV_HINT, rank=0.9 if hint_first else 0.7)
    fact = _hit("python_default", "Python 3.10 is the default", rank=0.8)
    hits = [hint, fact] if hint_first else [fact, hint]
    kept, dropped = fq.drop_junk_and_restatements(hits)
    assert kept == hits and dropped == {}


_OTHER_HINT = "Checkout notes\n- Run tests with the 3.10 pytest."


def _keep_one_hint(hits):
    from server.memory.app.search.evidence import keep_one_hint

    work: dict = {}
    kept = keep_one_hint(hits, work)
    return kept, work.get("quality_dropped", {}).get("hint", 0)


def test_a_hint_drops_no_chunk_whose_words_it_holds():
    from server.memory.app.search.evidence import _dedup_redundant_chunks

    hint = _hit("hint:aa", _ENV_HINT, rank=0.9)
    chunk = _hit("chunk:1", "Project checkout: the default python has no pytest.", source="chunk")
    assert _dedup_redundant_chunks([hint, chunk]) == [hint, chunk]
    # a fact with those words still drops the chunk
    fact = _hit("checkout_python", _ENV_HINT, rank=0.9)
    assert _dedup_redundant_chunks([fact, chunk]) == [fact]


def test_the_hint_kept_is_the_closest():
    # An entity boost ranks the first above the second; the noise floor (0.64) after the
    # cap reads similarity and would take it, leaving no hint.
    boosted = _hit("hint:aa", _ENV_HINT, sim=0.60, rank=0.80)
    fact = _hit("user_coffee_type", "User's coffee type is espresso", sim=0.7, rank=0.75)
    closer = _hit("hint:bb", _OTHER_HINT, sim=0.68, rank=0.72)
    assert _keep_one_hint([boosted, fact, closer]) == ([fact, closer], 1)
    # equal similarity: the higher rank
    tied = _hit("hint:cc", _OTHER_HINT, sim=0.68, rank=0.9)
    assert _keep_one_hint([closer, tied]) == ([tied], 1)
    assert _keep_one_hint([boosted, fact]) == ([boosted, fact], 0)


def test_a_hint_naming_the_identifier_is_no_closer():
    # loom_search's precision floor reads similarity alone and would take the named one
    closer = _hit("hint:aa", _ENV_HINT, sim=0.70)
    named = _hit("hint:bb", _OTHER_HINT, sim=0.40)  # names the query's identifier
    named.score_components = {"identifier_match": 1.0}
    assert _keep_one_hint([named, closer]) == ([closer], 1)


def test_a_hint_with_source_anchor_is_never_capped():
    pooled = _hit("hint:aa", _ENV_HINT, sim=0.66)
    anchor = _hit("hint:bb", _OTHER_HINT, source="anchor", sim=0.70)
    other_anchor = _hit("hint:cc", _OTHER_HINT, source="anchor", sim=0.5)
    chunk = _hit("chunk:1", "hint:dd", source="chunk", sim=0.9)  # no stored row
    hits = [pooled, anchor, other_anchor, chunk]
    assert _keep_one_hint(hits) == (hits, 0)


@pytest.mark.parametrize("hint_source", ["fact", "anchor"])
def test_a_hint_note_neither_drops_evidence_nor_is_dropped_as_it(hint_source):
    short = _hit("hint:aa", "Tests\n- run .venv/bin/pytest", source=hint_source, rank=0.9)
    # The session's summary holds every word of the short hint; the cap may drop the hint.
    summary = _hit(
        "summary:s1", "Tests: the session would run .venv/bin/pytest.", source="summary", rank=0.7
    )
    fact = _hit("python_default", "Python 3.10 is the default", rank=0.8)
    env = _hit("hint:bb", _ENV_HINT, source=hint_source, rank=0.6)  # holds the fact's words
    kept, dropped = fq.drop_junk_and_restatements([short, fact, summary, env])
    assert {h.memory_key for h in kept} == {"hint:aa", "python_default", "summary:s1", "hint:bb"}
    assert "restated_evidence" not in dropped


def _pool(monkeypatch, hits, *, quality_filter=True, dated_out=()):
    """`_drop_excluded_and_duplicates`'s context over `hits`, with every trim but the
    quality filter, the date window (dropping `dated_out`) and the hint cap a no-op."""
    from server.memory.app import code_link_reads
    from server.memory.app.search import assemble

    async def same(hits, *_):
        return hits

    async def nothing(*_, **__):
        return 0

    async def none_withheld(*_):
        return []

    async def date_window(hits, *_):
        return [h for h in hits if h.memory_key not in dated_out]

    monkeypatch.setattr(assemble, "collapse_rows", lambda hits, _ns: hits)
    monkeypatch.setattr(assemble, "hide_pool_duplicates", nothing)
    monkeypatch.setattr(assemble, "drop_stated", nothing)
    monkeypatch.setattr(assemble, "annotate_pool_superseded", nothing)
    monkeypatch.setattr(assemble, "_enforce_hard_tag_filter", same)
    monkeypatch.setattr(assemble, "_enforce_agent_scope", lambda hits, *_: hits)
    monkeypatch.setattr(
        assemble,
        "date_window",
        SimpleNamespace(asked=lambda _input: bool(dated_out), enforce_date_window=date_window),
    )
    monkeypatch.setattr(code_link_reads, "annotate_hits", none_withheld)
    return SimpleNamespace(
        input=SimpleNamespace(
            org="o",
            namespace="n",
            exclude_keys=None,
            quality_filter=quality_filter,
            reviewed_only=False,
            _serve_line=None,
            _follow_replaced=False,
        ),
        all_hits=list(hits),
        actual_work={},
        namespaces=["n"],
        stale_dropped=0,
        stale_versions={},
    )


@pytest.mark.asyncio
async def test_the_pool_keeps_a_hint_a_later_drop_leaves(monkeypatch):
    from server.memory.app.search import assemble

    older = _hit("hint:aa", _ENV_HINT, sim=0.7)
    newer = _hit("hint:bb", _OTHER_HINT, sim=0.6)
    ctx = _pool(monkeypatch, [older, newer], dated_out={"hint:aa"})
    await assemble._drop_excluded_and_duplicates(ctx)
    assert ctx.all_hits == [newer] and "quality_dropped" not in ctx.actual_work


@pytest.mark.asyncio
async def test_the_pool_counts_the_hints_it_leaves_beside_the_junk(monkeypatch):
    from server.memory.app.search import assemble

    junk = _hit("what_i_test", "random stuff", sim=0.9)
    near = _hit("hint:aa", _ENV_HINT, sim=0.7)
    far = _hit("hint:bb", _OTHER_HINT, sim=0.6)
    ctx = _pool(monkeypatch, [junk, near, far])
    await assemble._drop_excluded_and_duplicates(ctx)
    assert ctx.all_hits == [near]
    assert ctx.actual_work["quality_dropped"] == {"probe": 1, "hint": 1}
    ctx = _pool(monkeypatch, [near, far])
    await assemble._drop_excluded_and_duplicates(ctx)
    assert ctx.actual_work["quality_dropped"] == {"hint": 1}


@pytest.mark.asyncio
async def test_without_the_quality_filter_every_hint_stays(monkeypatch):
    from server.memory.app.search import assemble

    hints = [_hit("hint:aa", _ENV_HINT, sim=0.7), _hit("hint:bb", _OTHER_HINT, sim=0.6)]
    ctx = _pool(monkeypatch, hints, quality_filter=False)
    await assemble._drop_excluded_and_duplicates(ctx)
    assert ctx.all_hits == hints and ctx.actual_work == {}


def test_a_chunk_with_the_answer_is_not_a_question_echo():
    text = "[user @ 09-24] which coffee? [assistant @ 09-24] espresso, double"
    assert fq.chunk_junk_class(text) is None


def test_digest_narration_summary_leaves():
    s = _hit(
        "summary:f2c46ffb",
        "On 2026-09-20, the user edited a file located at /Users/l/.claude/projects/x.md",
        source="summary",
    )
    kept, dropped = fq.drop_junk_and_restatements([s])
    assert kept == [] and sum(dropped.values()) == 1


_DIGEST_FACTS = [
    "User lives in Lisbon.",
    "User has two sisters.",
    "User is allergic to peanuts.",
    "User plays the cello.",
]


@pytest.mark.parametrize(
    "lines",
    [
        ["User opened a bakery downtown in March.", "User's shop has a blue door.", *_DIGEST_FACTS],
        [*_DIGEST_FACTS[:2], "User's attempt to get a visa was refused in June.", *_DIGEST_FACTS],
        # a work word in one line says nothing about the line above it
        [
            "User opened a bakery downtown in March.",
            "User keeps her recipe repo tidy.",
            *_DIGEST_FACTS,
        ],
        ["User read lines 1-1000 of server/main.py.", *_DIGEST_FACTS],
    ],
    ids=["first-line", "middle-line", "work-word-below", "junk-line"],
)
def test_one_line_of_a_digest_hides_no_other(lines):
    digest = _hit("summary:s1", "\n".join(lines), source="summary")
    assert fq.drop_junk_and_restatements([digest]) == ([digest], {})


def test_a_digest_of_junk_lines_leaves():
    text = (
        "On 2026-09-20, the user edited a file located at /Users/l/notes/x.md\n\n"
        "On 2026-09-20, the user read lines 1-1000 of server/main.py"
    )
    digest = _hit("summary:s1", text, source="summary")
    assert fq.drop_junk_and_restatements([digest]) == ([], {"narration": 1})


def test_facts_first_lifts_a_close_fact_over_the_transcript():
    chunk = _hit(
        "chunk:1", "we talked about the renameTempPart race", source="chunk", sim=0.60, rank=0.9
    )
    fact = _hit(
        "renametemppart_regression", "renameTempPart races with DROP PART", sim=0.52, rank=0.4
    )
    far = _hit("fav_place", "mountain", sim=0.30, rank=0.3)
    out = fq.facts_first([chunk, fact, far])
    assert out[0] is fact and fact.rank_score > chunk.rank_score
    assert "fact_first_lift" in fact.score_components
    assert far.rank_score == 0.3  # outside the margin: not lifted


def test_evidence_restating_a_ranked_fact_leaves():
    fact = _hit("user_coffee_type", "User's coffee type is espresso", rank=0.9)
    summ = _hit(
        "summary:1",
        "The user said their coffee type is espresso, daily",
        source="summary",
        rank=0.5,
    )
    other = _hit("chunk:2", "an unrelated build log line", source="chunk", rank=0.4)
    dropped: dict[str, int] = {}
    out = fq._drop_redundant_evidence([fact, summ, other], dropped)
    assert out == [fact, other] and dropped == {"restated_evidence": 1}


# ── pool widening ────────────────────────────────────────────────────────────


def test_quality_pool_widens_then_caps():
    from server.memory.app.search.plan import _quality_pool

    s = SimpleNamespace(memory_search_quality_pool_multiplier=3, memory_search_max_pool_top_k=150)
    on = SimpleNamespace(quality_filter=True, top_k=10)
    off = SimpleNamespace(quality_filter=False, top_k=10)
    assert _quality_pool(on, 30, s) == 90
    assert _quality_pool(off, 30, s) == 30
    assert _quality_pool(on, 90, s) == 150
    assert _quality_pool(SimpleNamespace(quality_filter=True, top_k=200), 600, s) == 200


def test_loom_search_and_context_pack_ask_for_the_filter():
    import inspect

    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import context_pack as context

    assert MemorySearchInput.model_fields["quality_filter"].default is False
    from server.memory.app.loom_search import fanout

    assert "quality_filter=True" in inspect.getsource(fanout)
    assert "quality_filter=True" in inspect.getsource(context)


# ── MCP: precision floor and chunk cap ───────────────────────────────────────


def _payload(*rows):
    return {"memory": {"results": [dict(r) for r in rows]}}


def test_precision_floor_is_the_calibrated_midpoint(monkeypatch):
    from server.memory.app import embedder_calibration as ec
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(ec, "effective_noise_floor", lambda _d: 0.218)
    monkeypatch.setattr(ec, "effective_hyde_fallback_threshold", lambda _d: 0.517)
    assert af.precision_floor() == pytest.approx(0.3675)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.3)
    assert af.precision_floor() == 0.3


def test_precision_floor_holds_foreign_rows_to_a_margin(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_foreign_margin", 0.08)
    p = _payload(
        {"memory_key": "home_hi", "namespace": "z", "similarity": 0.40},
        {"memory_key": "home_lo", "namespace": "z", "similarity": 0.30},
        {"memory_key": "far_mid", "namespace": "sre", "similarity": 0.40},
        {"memory_key": "far_hi", "namespace": "sre", "similarity": 0.50},
        {"memory_key": "pinned", "namespace": "z"},
    )
    assert af.apply_precision_floor(p, "z", floor=0.37) == 2
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["home_hi", "far_hi", "pinned"]


def test_precision_floor_keeps_a_past_time_hit_with_no_measured_similarity():
    # A version at another time with no measured similarity is `words`: its similarity
    # is 0.
    p = _payload(
        {"memory_key": "words", "namespace": "z", "similarity": 0.0, "matched_on": "words"},
        {"memory_key": "vector", "namespace": "z", "similarity": 0.1, "matched_on": "vector"},
    )
    assert af.apply_precision_floor(p, "z", floor=0.37) == 1
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["words"]


def test_a_past_time_hit_with_no_measured_similarity_stays_behind_a_lead(monkeypatch):
    # An unchanged key found by its vector leads; a key edited since, found by the words of
    # its earlier text, has no measured similarity to set beside the lead's and is served
    # too.
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.37)
    p = _payload(
        {"memory_key": "kept", "namespace": "z", "similarity": 0.6, "matched_on": "vector"},
        {"memory_key": "edited", "namespace": "z", "similarity": 0.0, "matched_on": "words"},
        {"memory_key": "far", "namespace": "z", "similarity": 0.4, "matched_on": "vector"},
    )
    af.answer_first(p, "z")
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["kept", "edited"]
    assert p[af.HELD_BACK] == {"memory": {"home_fact_leads": 1}}


@pytest.mark.parametrize("source", ["fact", "anchor"])
def test_named_fact_survives_the_calibrated_floor_and_keeps_other_evidence(monkeypatch, source):
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(af, "precision_floor", lambda: 0.37)
    key = "accounts/plan"
    row = dict(memory_key=key, source=source, namespace="team", status="active", similarity=0.12)
    ref = dict(memory_key="notes", namespace="home", content_excerpt=key, similarity=0.88)
    near = dict(memory_key="near", namespace="home", content_excerpt=key, similarity=0.18)
    p = _payload(row, ref, near)
    p["knowledge"] = {"results": [{"namespace": "other"}]}
    p["conversations"] = {"results": [1, 2, 3, 4]}
    named = frozenset({id(p["memory"]["results"][0])})
    assert af.answer_first(p, "home", named=named).row is None
    assert p["memory"]["results"] == [row, ref]
    assert len(p["knowledge"]["results"]) == 1
    assert len(p["conversations"]["results"]) == 4
    assert p[af.HELD_BACK] == {"memory": {"below_precision_floor": 1}}
    p = _payload(row, ref, near)
    named = frozenset({id(p["memory"]["results"][0])})
    lead = af.answer_first(p, "home", named=named, explain=True)
    assert p["memory"]["results"] == [row, ref, near]
    assert lead.kept_by_explain == {id(p["memory"]["results"][2])}


def _search_row(key, text, similarity, *, source="fact", rank=None):
    from server.memory.api.models_search import _MemorySearchHit

    return _MemorySearchHit(
        memory_key=key,
        content_excerpt=text,
        memory_type="semantic",
        source=source,
        namespace="home",
        status="active",
        similarity=similarity,
        distance=1.0 - similarity,
        rank_score=similarity if rank is None else rank,
    )


def _fuse(query, rows, **kw):
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.ranking import _apply_global_fusion, _pin_identifiers

    req = MemorySearchInput(org="acme", namespace="home", query=query, **kw)
    ctx = SimpleNamespace(input=req, all_hits=rows, actual_work={})
    _apply_global_fusion(ctx)
    _pin_identifiers(ctx)
    return req


@pytest.mark.parametrize(
    "mark",
    ["_code_ranked_down", "_upstream_ranked_down", "_kind_ranked_down", "_elsewhere_ranked_down"],
)
@pytest.mark.parametrize("places", [0, 3])
def test_a_named_fact_with_a_spent_mark_cannot_bypass_the_precision_floor(
    monkeypatch, mark, places
):
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.loom_search.fanout import _served_memory
    from server.memory.app.search.output import move_stale
    from server.settings import settings
    from tests.unit._search_plan import section_plan

    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(af, "precision_floor", lambda: 0.37)
    old = _search_row("retired", "AccountSweep no longer runs at this hour.", 0.21)
    current = _search_row("current", "Use the controls on the active invoice job.", 0.71)
    rows = [current, old]
    req = _fuse("AccountSweep", rows)
    assert rows[0] is old
    setattr(old, mark, True)
    rows = move_stale(rows, req)
    assert old._code_settled
    if places:
        assert rows[0] is current
    output = MemorySearchOutput(results=rows, embedding_model="unit")
    output._settled_input = req
    result = SimpleNamespace(value=output, leg=SimpleNamespace(state="searched"))
    served = _served_memory(section_plan("memory"), result)
    assert not served.named
    payload = {"memory": served.section}
    af.answer_first(payload, "home", moved=served.moved, named=served.named)
    assert [r["memory_key"] for r in payload["memory"]["results"]] == ["current"]


def test_an_exact_fact_stays_above_a_reference_lifted_over_a_chunk():
    from server.memory.domain.context_block import assemble_context_block

    key = "accounts/review"
    wanted = _search_row(key, "The reviewer signs the final balance on Friday.", 0.12, rank=0.012)
    rows = [
        _search_row(
            "chunk:ledger",
            "Discuss the terms of the annual report.",
            0.59,
            source="chunk",
            rank=0.024,
        ),
        _search_row("notes", f"See {key} for the invoice review.", 0.53, rank=0.022),
        wanted,
    ]
    _fuse(key, rows)
    clean, work = fq.drop_junk_and_restatements(_dedup_redundant_chunks(rows))
    assert work["fact_first_lift"] >= 1
    assert assemble_context_block(clean, top_k=1) == [wanted]


def test_an_anchor_without_the_fact_filters_has_no_named_lift():
    other = _search_row("guide", "Use the current procedure.", 0.68)
    miss = _search_row("a/b", "The old documentation is elsewhere.", 0.08, source="anchor")
    rows = [other, miss]
    _fuse("a/b", rows, memory_type="procedural", category="hard", entity_filter=["alice"])
    assert rows[0] is other
    assert "named_match" not in miss.score_components


def test_a_symbol_cannot_override_a_configured_floor_or_quality_controls(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(af, "precision_floor", lambda: 0.37)
    row = dict(
        memory_key="ops",
        content_excerpt="Check AccountSweep.",
        source="fact",
        namespace="team",
        status="active",
        similarity=0.21,
    )
    p = _payload(
        row,
        {**row, "memory_key": "hint:xyz"},
        {**row, "source": "chunk"},
        {**row, "status": "proposed"},
        {**row, "status": "superseded"},
        {**row, "below_threshold": True},
        {**row, "content_excerpt": "AccountSweeper"},
        row,
    )
    moved = frozenset([id(p["memory"]["results"][-1])])
    named = frozenset(
        id(h) for h in p["memory"]["results"] if h["content_excerpt"] == "Check AccountSweep."
    )
    eligible = af.named_facts(p["memory"], named, moved, "AccountSweep", "team")
    af.answer_first(p, "team", named=eligible, moved=moved)
    assert p["memory"]["results"] == [row]
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.37)
    p = _payload(row)
    named = frozenset({id(p["memory"]["results"][0])})
    af.answer_first(
        p, "team", named=af.named_facts(p["memory"], named, moved, "AccountSweep", "team")
    )
    assert p["memory"]["results"] == []


def test_an_exact_key_keeps_the_threshold_warning_that_drops_a_reference(monkeypatch):
    from server.memory.app.loom_search.fanout import drop_flagged_hits
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(af, "precision_floor", lambda: 0.35)
    key = "accounts/plan"
    row = dict(
        memory_key=key, source="fact", status="active", similarity=0.11, below_threshold=True
    )
    p = _payload(row, {**row, "memory_key": "other"}, dict(memory_key="high", similarity=0.61))
    mem = p["memory"]
    ids = frozenset(id(h) for h in mem["results"])
    named = af.named_facts(mem, ids, frozenset(), key, "home")
    p["memory"] = drop_flagged_hits(mem, named=named)
    af.answer_first(p, "home", named=named)
    assert p["memory"]["results"] == [row, dict(memory_key="high", similarity=0.61)]
    assert p["memory"]["below_threshold_dropped"] == 1


def test_a_verified_exact_match_keeps_its_low_similarity_warning(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    match = dict(
        source="fact",
        status="active",
        memory_key="ops/guide",
        similarity=0.18,
        verified=True,
        below_threshold=True,
        content_excerpt="TraceIntakeDrift",
    )
    p = _payload(match, {**match, "verified": False}, {**match, "status": "superseded"})
    mem = p["memory"]
    matches = frozenset(id(h) for h in mem["results"])
    named = af.named_facts(mem, matches, frozenset(), "TraceIntakeDrift", "home")
    assert named == {id(mem["results"][0])}
    af.answer_first(p, "home", named=named)
    assert mem["results"] == [match]


def test_precision_floor_zero_disables():
    p = _payload({"memory_key": "a", "similarity": 0.01})
    assert af.apply_precision_floor(p, "z", floor=0.0) == 0


def test_chunks_behind_a_home_fact_are_capped():
    p = _payload(
        {"memory_key": "fact", "namespace": "z", "source": "fact"},
        {"memory_key": "chunk:1", "namespace": "z", "source": "chunk"},
        {"memory_key": "chunk:2", "namespace": "z", "source": "chunk"},
        {"memory_key": "chunk:3", "namespace": "z", "source": "chunk"},
    )
    assert af.cap_chunks_behind_fact(p, "z") == 2
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["fact", "chunk:1"]
    only_chunks = _payload(
        {"memory_key": "chunk:1", "source": "chunk"}, {"memory_key": "chunk:2", "source": "chunk"}
    )
    assert af.cap_chunks_behind_fact(only_chunks, "z") == 0


def test_chunks_behind_a_hint_note_alone_are_not_capped():
    # a session's hint holds several claims: it is not the one answer a chunk repeats
    p = _payload(
        {"memory_key": "hint:aa", "namespace": "z", "source": "fact"},
        {"memory_key": "chunk:1", "namespace": "z", "source": "chunk"},
        {"memory_key": "chunk:2", "namespace": "z", "source": "chunk"},
    )
    assert af.cap_chunks_behind_fact(p, "z") == 0 and len(p["memory"]["results"]) == 3


def test_chunks_behind_a_fact_the_search_ranked_down_are_not_capped():
    p = _payload(
        {"memory_key": "chunk:1", "namespace": "z", "source": "chunk"},
        {"memory_key": "chunk:2", "namespace": "z", "source": "chunk"},
        {"memory_key": "fact", "namespace": "z", "source": "fact"},
    )
    stale = frozenset({id(p["memory"]["results"][2])})
    assert af.cap_chunks_behind_fact(p, "z", stale) == 0


def test_answer_first_says_why_weak_hits_left(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.37)
    p = _payload({"memory_key": "weak", "namespace": "z", "similarity": 0.2, "source": "fact"})
    af.answer_first(p, "z")
    assert p["memory"]["results"] == []
    assert p[af.HELD_BACK] == {"memory": {"below_precision_floor": 1}}
    assert held_back_text(p) == (
        " Withheld 1 memory hit(s): too weak to be an answer (explain=true shows them)."
    )
    kept = _payload({"memory_key": "weak", "namespace": "z", "similarity": 0.2})
    af.answer_first(kept, "z", explain=True)
    assert len(kept["memory"]["results"]) == 1


# ── the cleanup's classifier (dry run by default; never deletes) ────────────


def test_cleanup_classes_junk_and_names_the_canonical_of_a_restatement():
    from server.memory.app.activity_trivia_cleanup import candidate_line, classify_junk

    rows = [
        {"memory_key": "coffee_type", "value": '"espresso"'},
        {"memory_key": "what_i_test", "value": "random stuff"},
        {"memory_key": "user_coffee_type", "value": "User's coffee type is Espresso."},
        {"memory_key": "fav_place", "value": "mountain"},
    ]
    out = {r["memory_key"]: r for r in classify_junk(rows)}
    assert set(out) == {"what_i_test", "user_coffee_type"}
    assert out["what_i_test"]["class"] == "probe"
    assert out["user_coffee_type"]["canonical"] == "coffee_type"
    assert candidate_line(out["user_coffee_type"]).startswith("[restatement of coffee_type] ")


@pytest.mark.asyncio
async def test_cleanup_finds_what_a_person_did_only_on_a_coding_row():
    from server.memory.app import activity_trivia_cleanup as atc

    tags = {
        "plugin": ["source:claude-code"],
        "replay": ["crystallized", "from_observation"],
        "chat": [],
    }

    class _Rows:
        async def query_all(self, sql, params):
            if sql is not atc.CANDIDATES_SQL:
                return []
            assert "tags" in sql.split("FROM")[0]
            value = "User opened a bakery downtown in March."
            return [{"memory_key": k, "value": value, "tags": t} for k, t in tags.items()]

    found = await atc.find(_Rows(), "o", "ns")
    assert found["scanned"] == 3
    assert [r["memory_key"] for r in found["candidates"]] == ["plugin", "replay"]


def test_cleanup_leaves_a_hint_note_and_the_facts_its_words_contain():
    from server.memory.app.activity_trivia_cleanup import classify_junk

    rows = [
        {"memory_key": "hint:aa", "value": _ENV_HINT, **_HINT_ROW},
        {"memory_key": "python_default", "value": "Python 3.10 is the default"},
    ]
    assert classify_junk(rows) == []


def test_cleanup_apply_labels_with_the_class(monkeypatch):
    import asyncio

    from server.memory.app import activity_trivia_cleanup as atc
    from server.memory.app import apply_ops as memory_apply

    seen = []

    async def fake(inp):
        seen.append(inp)
        return MemoryApplyOutput(
            action=inp.action,
            dry_run=inp.dry_run,
            target="keys",
            matched=len(inp.target.keys),
            would_apply=len(inp.target.keys),
        )

    monkeypatch.setattr(memory_apply, "handle_memory_apply", fake)
    cands = [
        {"memory_key": "a", "agent": "x", "user_id": "-", "session_id": "-", "class": "probe"},
        {"memory_key": "b", "agent": "x", "user_id": "-", "session_id": "-", "class": "narration"},
    ]
    totals = asyncio.run(atc.apply("o", "ns", cands, action="label", **atc.junk_apply_kwargs(True)))
    assert totals["would_apply"] == 2 and totals["applied"] == 0
    assert all(i.dry_run for i in seen)
    assert sorted(tuple(i.label.tags) for i in seen) == [
        ("fact_quality_junk", "junk:narration"),
        ("fact_quality_junk", "junk:probe"),
    ]
    assert all(i.reason == "junk-class row, not a fact" for i in seen)


def test_cleanup_apply_with_execute_previews_and_sends_the_previewed_rows(monkeypatch):
    """With `execute` each slice is previewed by keys and then enforced by rows: the rows
    the preview answered as `would_apply`, at the versions it showed. A second call that
    named keys, or a row the preview refused, would write what no preview showed."""
    import asyncio

    from server.memory.app import activity_trivia_cleanup as atc
    from server.memory.app import apply_ops as memory_apply

    seen = []
    versions = {"a": 2**53 + 1, "b": 12, "locked": 13}

    async def fake(inp):
        seen.append(inp)
        out = MemoryApplyOutput(action=inp.action, dry_run=inp.dry_run, target=inp.target.kind)
        if inp.dry_run:
            for key in inp.target.keys:
                status = "refused" if key == "locked" else "would_apply"
                out.rows.append(ApplyRow(memory_key=key, status=status, version=versions[key]))
            out.matched, out.would_apply, out.refused = 3, 2, 1
        else:
            # "b" moved between the two calls
            out.matched, out.applied, out.refused = 2, 1, 1
        return out

    monkeypatch.setattr(memory_apply, "handle_memory_apply", fake)
    cands = [
        {"memory_key": key, "agent": "x", "user_id": "u", "session_id": "-"} for key in versions
    ]
    totals = asyncio.run(atc.apply("o", "ns", cands, execute=True))
    preview, enforcing = seen
    assert (preview.dry_run, preview.target.keys) == (True, ["a", "b", "locked"])
    assert (enforcing.dry_run, enforcing.target.keys) == (False, None)
    assert [(r.memory_key, r.version) for r in enforcing.target.rows] == [
        ("a", versions["a"]),
        ("b", versions["b"]),
    ]
    assert (enforcing.agent, enforcing.user_id, enforcing.action) == ("x", "u", "demote")
    assert (enforcing.demote, enforcing.reason) == (preview.demote, preview.reason)
    assert totals == {"groups": 1, "matched": 3, "applied": 1, "would_apply": 0, "refused": 2}

    # A preview with nothing to apply sends no second call.
    seen.clear()
    locked = [{"memory_key": "locked", "agent": "x", "user_id": "u", "session_id": "-"}]

    async def all_refused(inp):
        seen.append(inp)
        return MemoryApplyOutput(
            action=inp.action,
            dry_run=True,
            target="keys",
            matched=1,
            refused=1,
            rows=[ApplyRow(memory_key="locked", status="refused", version=13)],
        )

    monkeypatch.setattr(memory_apply, "handle_memory_apply", all_refused)
    totals = asyncio.run(atc.apply("o", "ns", locked, execute=True))
    assert len(seen) == 1 and totals["applied"] == 0 and totals["refused"] == 1


def test_actor_names_come_from_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.domain import fact_quality as fq

    text = "Jane Doe read lines 1-200 of the file server/main.py."
    monkeypatch.setattr(fq.settings, "memory_quality_actor_names", "")
    assert fq.junk_class("k", text) is None
    monkeypatch.setattr(fq.settings, "memory_quality_actor_names", "jane,jane doe")
    assert fq.junk_class("k", text) == "narration"
    assert "jane" not in fq.content_words("Jane prefers dark mode")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quality_filter", "case"),
    [(True, "window"), (False, "window"), (True, "parked"), (True, "same")],
)
async def test_a_retry_pass_merges_in_no_second_hint(monkeypatch, quality_filter, case):
    import server.memory.app.search as search_pkg
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    def wire(key, text, score):
        return _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=text,
            distance=1.0 - score,
            similarity=score,
            rank_score=score,
            source="fact",
            session_id="s1",
            namespace="n",
        )

    first = wire("hint:aa", _ENV_HINT, 0.5)  # each pass kept its own closest hint
    retried = wire("hint:bb", _OTHER_HINT, 0.55)
    fact = wire("user_coffee_type", "User's coffee type is espresso", 0.6)
    if case == "same":  # the retry finds the parked hint again, closer to its own query
        retried = wire("hint:aa", _ENV_HINT, 0.58)
    parked = case != "window"

    async def judge(_query, _excerpts):
        return False, "how do I run the tests?"

    async def search(_input):
        return SimpleNamespace(results=[retried])

    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(
            org="o",
            namespace="n",
            query="q",
            recipe="quality",
            top_k=5,
            quality_filter=quality_filter,
        ),
        # parked: the first pass's hint ranked below the window, for the next page
        final_hits=[fact] if parked else [first],
        page_tail=[first] if parked else [],
        type_scope=None,
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", judge)
    monkeypatch.setattr(search_pkg, "handle_memory_search", search)
    await fallbacks._maybe_iterative_retry(ctx)
    keys = [h.memory_key for h in ctx.final_hits]
    if case == "same":
        # one stored hint: nothing is dropped, and the copy parked stays, as any row's does
        assert keys == ["user_coffee_type", "hint:aa"] and ctx.page_tail == [first]
        assert ctx.actual_work.get("quality_dropped") is None
        return
    want = ["hint:bb"] if quality_filter else ["hint:bb", "hint:aa"]
    assert keys == (["user_coffee_type", "hint:bb"] if parked else want)
    assert ctx.page_tail == []
    assert ctx.actual_work.get("quality_dropped") == ({"hint": 1} if quality_filter else None)


def test_a_hint_line_that_does_not_fit_leaves_the_shorter_lines_after_it():
    from server.memory.domain.evidence_pack import EvidenceItem, pack_evidence

    def line(key, chars, **kw):
        return EvidenceItem(citation=f"memory:n/{key}", text="x" * chars, group=key, **kw)

    items = [
        line("a", 400, score=0.9),
        line("b", 400, score=0.8),
        line("hint:aa", 1250, score=0.7, skip_if_unfit=True),
        line("c", 300, score=0.6),
    ]
    packed = pack_evidence(items, char_budget=2000)
    assert packed.citations == ["memory:n/a", "memory:n/b", "memory:n/c"] and packed.truncated
    # without the mark the long line ends the list, as for any other row
    items[2] = line("hint:aa", 1250, score=0.7)
    assert pack_evidence(items, char_budget=2000).citations == ["memory:n/a", "memory:n/b"]


def test_a_recalled_hint_line_is_marked_skip_if_unfit():
    from server.memory.app.context_pack import _hit_evidence

    def wire(key):
        from server.memory.api.models_search import _MemorySearchHit

        return _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=_ENV_HINT,
            distance=0.3,
            similarity=0.7,
            namespace="n",
        )

    def item(key):
        return _hit_evidence(wire(key), "n", group="fact", score=0.5, author="")

    assert item("hint:aa").skip_if_unfit and not item("user_coffee_type").skip_if_unfit


@pytest.mark.parametrize("words_of", ["short", "long"])
def test_a_hint_takes_neither_words_nor_room_from_the_block_rows_after_it(words_of):
    from server.memory.domain.context_block import assemble_context_block

    hint = _hit("hint:aa", _ENV_HINT, rank=0.9)
    # an anchor row whose words the hint holds, or a chunk that fits only beside no hint
    row = (
        _hit("anchor:1", "The default python has no pytest", source="anchor", rank=0.5)
        if words_of == "short"
        else _hit("chunk:1", "release notes list " * 14, source="chunk", rank=0.5)
    )
    budget = 0 if words_of == "short" else 70
    out = assemble_context_block([hint, row], top_k=10, max_block_tokens=budget)
    assert [h.memory_key for h in out] == ["hint:aa", row.memory_key]


def test_a_skipped_hint_line_leaves_the_fact_slots_to_the_facts():
    from server.memory.app.context_pack import _line_group
    from server.memory.domain.evidence_pack import EvidenceItem, pack_evidence

    def line(key, chars, score, source="fact"):
        h = SimpleNamespace(memory_key=key, namespace="n", source=source, governed=None)
        return EvidenceItem(
            citation=f"memory:n/{key}",
            text="x" * chars,
            group=_line_group(h, "n"),
            score=score,
            skip_if_unfit=key.startswith("hint:"),
        )

    items = [
        line("f1", 800, 0.9),
        line("hint:aa", 1250, 0.8),
        line("f2", 300, 0.7),
        line("f3", 300, 0.6),
        line("a1", 900, 0.5, source="anchor"),
    ]
    packed = pack_evidence(items, char_budget=2000)
    assert packed.citations == ["memory:n/f1", "memory:n/f2", "memory:n/f3"]


def test_a_pinned_hint_too_long_for_a_taken_up_namespace_leaves_the_pins_after_it():
    from server.memory.app.context_pack import _other_pins
    from server.memory.app.stack import RecallGuidance

    def pin(key, value):
        return SimpleNamespace(
            memory_key=key,
            value=value,
            tags=[],
            valid_at=None,
            created_at=None,
            status="active",
            actor="",
            memory_type="semantic",
        )

    pins = [pin("hint:aa", "note " * 1000), pin("deploy_days", "Deploys go out on Tuesdays.")]
    listed = RecallGuidance([None, None], [None, None], [None, None], [None, None])
    assert _other_pins("team", pins, listed, 800).citations == ["memory:team/deploy_days"]
