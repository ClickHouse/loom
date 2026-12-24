"""memory.stack serves the event of an out-of-date pinned or recent entry, and none once
its writer kept the text after the event: both layers' SELECTs read the attestation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import usage_counters
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.app import for_file, stack
from server.memory.domain.request_repo import set_request_repo, set_request_repos
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.event_ref_fakes import MERGED_AT, WIDGETS_TAG, pr_12_merged

_INPUT = MemoryStackInput(org="o", namespace="n", agent="a")
_STACK_TABLES = ("memory", "memory_usage_totals", "memory_reinforcement")


def _row(key: str, text: str, **over: Any) -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"id-{key}",
        "version": 1,
        "value": json.dumps(text),
        "content_sha256": hashlib.sha256(json.dumps(text).encode()).hexdigest(),
        "memory_type": "semantic",
        "status": "active",
        "actor": "",
        "tags": [WIDGETS_TAG],
        "files": [],
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "recall_count": 1,
    } | over


class _Mirror:
    """ClickHouse as the stack reads it: the pinned statement answers `pinned`, the
    recent-recall statement `recent`, each row cut to the columns the statement selects."""

    def __init__(self, pinned: list[dict[str, Any]], recent: list[dict[str, Any]]) -> None:
        self.pinned, self.recent = pinned, recent

    async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
        if sql == usage_counters.TOTALS_BY_ID:
            return []
        selected = sql.split("SELECT", 1)[1].split("FROM", 1)[0]
        columns = [c.strip() for c in selected.split(",")]
        rows = self.pinned if "pinned = 1" in sql else self.recent
        return [{c: r[c] for c in columns if c in r} for r in rows]


async def _fill(monkeypatch: pytest.MonkeyPatch, mirror: _Mirror | KeptCH) -> stack._StackFill:
    """The stack as its pinned and recent readers fill it from `mirror`."""

    async def unknown(_org: str, rows: list[dict[str, Any]]) -> list[str]:
        return ["unknown"] * len(rows)

    monkeypatch.setattr(for_file.pg, "enabled", lambda: False)
    monkeypatch.setattr(stack, "guidance_code_states", unknown)
    monkeypatch.setattr(stack, "guidance_source_states", unknown)
    fill = stack._StackFill(budget=1000)
    await stack._stack_pinned(mirror, _INPUT, fill)
    await stack._stack_recent(mirror, _INPUT, fill)
    return fill


async def _entries(
    monkeypatch: pytest.MonkeyPatch, mirror: _Mirror | KeptCH
) -> list[dict[str, Any]]:
    return stack._render(await _fill(monkeypatch, mirror), []).model_dump()["entries"]


@pytest.mark.asyncio
async def test_marked_pin_is_labelled_and_verify_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    pin = _row("auth", "Auth refactor in progress, waiting on PR #12.", pinned=1)
    recent = _row("login", "Login fix waits on PR #12.")
    plain = _row("deploys", "Deploys are Tue/Thu.", tags=[])
    pr_12_merged(monkeypatch, [pin, recent])
    entries = await _entries(monkeypatch, _Mirror([pin], [recent, plain]))
    by_key = {e["memory_key"]: e for e in entries}
    for key in ("auth", "login"):
        assert by_key[key]["event"]["ref"] == "#12" and by_key[key]["event"]["state"] == "merged"
        assert by_key[key]["use_guidance"]["reasons"][0] == "event_recheck_needed"
    assert "event" not in by_key["deploys"]

    # the writer kept both texts after the merge
    kept = {
        "verified_by": "human:ana",
        "verified_at": datetime(2026, 12, 10, 9, 0),
    }
    pin |= kept | {"verified_sha256": pin["content_sha256"]}
    recent |= kept | {"verified_sha256": recent["content_sha256"]}
    assert kept["verified_at"] > MERGED_AT
    entries = await _entries(monkeypatch, _Mirror([pin], [recent, plain]))
    assert [e["memory_key"] for e in entries] == ["auth", "login", "deploys"]
    assert all("event" not in e for e in entries)


@pytest.mark.asyncio
async def test_a_pinned_and_a_recent_entry_hold_the_id_of_their_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off the wire, a pinned or recent entry holds the id of the row it was read from."""
    pin = _row("auth", "Auth refactor in progress, waiting on PR #12.", pinned=1)
    recent = _row("login", "Login fix waits on PR #12.")
    pr_12_merged(monkeypatch, [pin, recent])
    fill = await _fill(monkeypatch, _Mirror([pin], [recent]))
    assert [(e.memory_key, e._memory_id) for e in fill.entries] == [
        ("auth", "id-auth"),
        ("login", "id-login"),
    ]
    served = json.dumps(stack._render(fill, []).model_dump(mode="json")["entries"])
    assert "id-auth" not in served and "id-login" not in served


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_stack_leaves_out_another_repositorys_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pinned or recent, a row tagged only with a repository the request does not name
    leaves before the limit; a request that names none keeps them all."""
    here, there = "repo:0123456789", "repo:ffffffffff"
    kept = KeptCH(tmp_path, *(ddl(t) for t in _STACK_TABLES))
    rows = [("untagged", []), ("here", [here]), ("fork", [there, here]), ("there", [there])]
    values = ", ".join(
        f"('o', 'n', 'a', '-', '-', '{key}_{pinned}', '\"x\"', {tags}, 1, {pinned}, 1)"
        for key, tags in rows
        for pinned in (0, 1)
    )
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"value, tags, version, pinned, recall_count) VALUES {values}"
    )

    async def served() -> set[str]:
        return {e["memory_key"] for e in await _entries(monkeypatch, kept)}

    everything = {f"{key}_{pinned}" for key, _ in rows for pinned in (0, 1)}
    set_request_repo(here)  # names the line of work alone
    assert await served() == everything
    set_request_repos(here)
    assert await served() == everything - {"there_0", "there_1"}
