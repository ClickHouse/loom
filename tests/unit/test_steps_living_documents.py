"""Erasure of parse records and anchors: a user's rows go by whole key, a namespace's
with it, and a completed erasure's re-verification counts both tables."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.store import steps_living_documents as living_steps
from tests.unit.ch_fake import RecordingCH

ANCHOR_KEY = ("acme-billing", "src/billing.py", "charge", "docs", "doc://b.md", "a1")


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    ran: list[tuple[str, str, dict[str, Any]]] = []

    async def delete(table: str, *, where: str, params: dict[str, Any], ch: Any) -> None:
        ran.append((table, where, params))

    monkeypatch.setattr(living_steps, "run_lightweight_delete", delete)
    return ran


def _anchor(key: tuple[str, ...]) -> dict[str, str]:
    return dict(zip(living_steps.SORT_KEYS["loom.document_anchors"], key, strict=True))


async def test_a_users_rows_go_by_whole_key(deletes: list[Any]) -> None:
    """Every version of a key goes, whoever wrote it: deleting only the user's versions
    would let FINAL serve an older one again."""
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT namespace", [{"namespace": "docs", "source_uri": "doc://a.md"}])
        .on("SELECT DISTINCT code_namespace", [_anchor(ANCHOR_KEY)])
        .on("SELECT count() AS n FROM loom.document_parses", [{"n": 2}])
        .on("SELECT count() AS n FROM loom.document_anchors", [{"n": 3}])
    )
    n, touched = await living_steps.delete_by_user("acme", ["ada", "ada@example.com"], ch=ch)
    assert n == 5
    assert touched == {("docs", "doc://a.md"), ("docs", "doc://b.md")}
    (parses_read,) = ch.statements("SELECT DISTINCT namespace, source_uri")
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in parses_read.sql
    assert parses_read.params == {"org": "acme", "uids": ["ada", "ada@example.com"]}
    assert [(t, p["keys"]) for t, _, p in deletes] == [
        ("loom.document_parses", [("docs", "doc://a.md")]),
        ("loom.document_anchors", [ANCHOR_KEY]),
    ]
    for _, where, _ in deletes:
        assert "user_id" not in where


async def test_a_users_keys_are_cut_to_what_one_form_field_carries(deletes: list[Any]) -> None:
    """ClickHouse refuses a bound parameter past `http_max_field_value_size`: the keys
    are cut by their rendered width, not by count."""
    path = "src/" + "billing/" * 20 + "charge.py"
    keys = [(*ANCHOR_KEY[:1], path, *ANCHOR_KEY[2:-1], f"a{i:023x}") for i in range(1_000)]
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT namespace", [])
        .on("SELECT DISTINCT code_namespace", [_anchor(k) for k in keys])
        .on("SELECT count() AS n", [{"n": 1}])
    )
    n, touched = await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    parts = [p["keys"] for _, _, p in deletes]
    assert len(parts) > 1 and [k for part in parts for k in part] == keys
    assert all(ch_params.fits(part) for part in parts)
    assert n == len(parts) and touched == {("docs", "doc://b.md")}


async def test_a_key_no_row_holds_any_more_runs_no_delete(deletes: list[Any]) -> None:
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT namespace", [{"namespace": "docs", "source_uri": "doc://a.md"}])
        .on("SELECT DISTINCT code_namespace", [])
        .on("SELECT count() AS n", [{"n": 0}])
    )
    assert await living_steps.delete_by_user("acme", ["ada"], ch=ch) == (
        0,
        {("docs", "doc://a.md")},
    )
    assert deletes == []


async def test_count_before_reads_both_tables_in_the_erasures_scope() -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 4}])
    cut = datetime(2026, 1, 5, tzinfo=UTC)
    assert (
        await living_steps.count_before(
            "acme", "user", "ada", spellings=["ada"], verified_at=cut, ch=ch
        )
        == 8
    )
    assert (
        await living_steps.count_before(
            "acme", "namespace", ["docs", "notes"], spellings=[], verified_at=cut, ch=ch
        )
        == 8
    )
    tables = [s.sql.split("FROM ")[1].split()[0] for s in ch.statements("SELECT count()")]
    assert tables == list(living_steps.LIVING_TABLES) * 2
    user, _, ns, _ = ch.statements("SELECT count()")
    assert user.params == {"uids": ["ada"], "org": "acme", "cut": cut}
    assert ns.params == {"ns": ["docs", "notes"], "org": "acme", "cut": cut}
