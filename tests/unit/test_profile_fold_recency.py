"""The profile fold reads dates and keeps the newest.

A fold with no dates and no supersession can carry a preference the user has
already replaced (on PersonaMem-v2, changed preferences scored 35.5 with memories alone and 32.3 with such a fold). The fold sees each fact's
date, oldest first, reads only current rows, and is told to keep the most
recent statement when two disagree.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.workers import profile_consolidation as pc
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


def test_render_fold_input_is_dated_oldest_first_and_skips_blanks() -> None:
    rows = [
        {"value": "Prefers dark mode.", "since": "2026-03-01 10:00:00"},
        {"value": "  ", "since": "2026-02-01"},
        {"value": "Prefers light mode now.", "since": "2026-05-09 08:00:00"},
        {"value": "Uses uv.", "since": ""},
    ]
    text = pc.render_fold_input(rows)
    assert text.splitlines() == [
        "- [2026-03-01] Prefers dark mode.",
        "- [2026-05-09] Prefers light mode now.",
        "- [undated] Uses uv.",
    ]
    assert pc.render_fold_input([]) == "" and pc.render_fold_input([{"value": ""}]) == ""


def test_render_fold_input_labels_habits_negatives_and_scope() -> None:
    rows = [
        {"value": "Uses pytest.", "since": "2026-10-01", "evidence_count": 10},
        {"value": "Tried Rust.", "since": "2026-10-02", "evidence_count": 1, "tags": ["drinks"]},
        {"value": "Used tabs.", "since": "2026-10-03", "tags": ["repo:aa6c006e85"]},
        {
            "value": "Keep lines short.",
            "since": "2026-10-04",
            "files": ["a.py", "b.py", "c.py", "d.py"],
        },
        {
            "value": "Suggest Docker.",
            "since": "2026-10-05",
            "evidence_count": 5,
            "tags": ["repo:aa6c006e85", "polarity:negative"],
            "files": ["a.py"],
        },
    ]
    assert pc.render_fold_input(rows).splitlines() == [
        "- [2026-10-01] [x10] Uses pytest.",
        "- [2026-10-02] Tried Rust.",
        "- [2026-10-03] [repo:aa6c006e85] Used tabs.",
        "- [2026-10-04] [files: a.py, b.py, c.py, d.py] Keep lines short.",
        "- [2026-10-05] [x5] [negative] [repo:aa6c006e85] [files: a.py] Suggest Docker.",
    ]


def test_a_line_break_in_a_label_keeps_each_fact_on_one_line() -> None:
    from server.memory.workers.structured_profile import render_facts

    rows = [
        {
            "value": "Uses pytest.",
            "since": "2026-10-01",
            "tags": ["repo:aa\nbb"],
            "files": ["notes/part\ntwo.md"],
        },
        {"value": "Wants short answers.", "since": "2026-10-02"},
    ]
    for render in (pc.render_fold_input, render_facts):
        assert render(rows).splitlines() == [
            "- [2026-10-01] [repo:aa bb] [files: notes/part two.md] Uses pytest.",
            "- [2026-10-02] Wants short answers.",
        ]


def test_fold_prompt_carries_the_recency_and_forget_rules() -> None:
    assert "MOST RECENT" in pc._FOLD_SYSTEM and "forget" in pc._FOLD_SYSTEM
    assert all(label in pc._FOLD_SYSTEM for label in ("[xN]", "[negative]", "[repo:", "[files:"))


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _preference(mid: str, value: str, status: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, status) VALUES ('o', 'n', "
        f"'a', 'u1', '-', 'user_{mid[-1]}', 'preference', '{value}', '{mid}', "
        f"'{value[0] * 64}', 1, '{status}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_fold_leaves_out_a_duplicate_row() -> None:
    """A duplicate's canonical row is the fact: the fold reads that one only."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.profile_sources import user_facts

    ch = _LocalCH(
        ddl("memory"),
        ddl("memory_usage_totals"),
        _preference("00000000-0000-0000-0000-00000000000a", "Uses uv.", "active"),
        _preference("00000000-0000-0000-0000-00000000000b", "Likes uv.", "duplicate"),
    )
    rows = await user_facts(
        org="o",
        namespace="n",
        user_id="u1",
        types=["preference", "decision"],
        limit=10,
        user_keys_only=True,
        scope=WHOLE_NAMESPACE,
        ch=ch,
    )
    assert [r["value"] for r in rows] == ["Uses uv."]


def _fact(key: str, value: str, **cols: str) -> str:
    """One preference of user u1; `cols` are extra columns as SQL literals."""
    names = ", ".join(cols)
    values = ", ".join(cols.values())
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_type, value, content_sha256, version, updated_at{', ' + names if cols else ''}) "
        f"VALUES ('o', 'n', 'a', 'u1', '-', '{key}', 'preference', '{value}', '{'a' * 64}', 1, "
        f"'2026-02-01 00:00:00'{', ' + values if cols else ''})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_fold_reads_only_current_rows_about_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fold reads the user's own current facts, each dated by when it became
    true, else when it last changed; nothing superseded, expired, past its
    `valid_to`, about someone else, labelled with a protected attribute, keyed off
    the user or asking to be forgotten."""
    ch = _LocalCH(
        ddl("memory"),
        ddl("memory_usage_totals"),
        _fact("user_editor", "Uses vim.", valid_at="'2026-01-15 00:00:00'"),
        _fact("user_shell", "Uses zsh."),
        _fact("user_old", "Uses nano.", status="'superseded'"),
        _fact("user_trial", "Tries emacs.", expires_at="'2020-01-01 00:00:00'"),
        _fact("user_job", "Works at night.", valid_to="'2020-01-01 00:00:00'"),
        _fact("user_gone", "Lives in Paris.", tags="['forget']"),
        _fact("user_friend", "Likes tea.", tags="['about:other']"),
        _fact("user_faith", "Prays daily.", tags="['attribute:religion']"),
        _fact("team_style", "Reviews on Fridays."),
    )
    read: list[dict[str, Any]] = []

    def _render(rows: list[dict[str, Any]]) -> str:
        read.extend(rows)
        return ""  # nothing to fold: the worker stops before the model

    monkeypatch.setattr(pc, "render_fold_input", _render)
    row = {"org": "o", "namespace": "n", "user_id": "u1"}
    assert await pc._consolidate_identity(ch, row, pc.ProfileConsolidationConfig()) is False
    assert sorted((r["value"], r["since"]) for r in read) == [
        ("Uses vim.", "2026-01-15 00:00:00"),
        ("Uses zsh.", "2026-02-01 00:00:00"),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_confirmed_habit_is_picked_before_a_newer_one_off() -> None:
    """With one place left, the fact confirmed 10 times wins over a newer one seen once."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.profile_sources import user_facts

    habit = "00000000-0000-0000-0000-00000000000a"
    one_off = "00000000-0000-0000-0000-00000000000b"
    ch = _LocalCH(
        ddl("memory"),
        ddl("memory_usage_totals"),
        _fact("user_tests", "Uses pytest.", memory_id=f"'{habit}'"),
        _preference(one_off, "Tried Rust.", "active"),
        "INSERT INTO loom.memory_usage_totals (memory_id, org, namespace, evidence_count) "
        f"VALUES ('{habit}', 'o', 'n', 9)",
    )
    rows = await user_facts(
        org="o",
        namespace="n",
        user_id="u1",
        types=["preference"],
        limit=1,
        user_keys_only=True,
        scope=WHOLE_NAMESPACE,
        ch=ch,
    )
    assert [(r["value"], r["evidence_count"]) for r in rows] == [("Uses pytest.", 10)]


def test_fold_config_reads_the_model_setting() -> None:
    from server.memory.workers.profile_consolidation import ProfileConsolidationConfig
    from server.settings import settings

    assert ProfileConsolidationConfig().model == settings.profile_consolidation_model
