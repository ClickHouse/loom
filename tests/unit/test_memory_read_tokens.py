"""Citation tokens use the same stored columns as point-read preconditions."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.write import served_sha256
from server.memory.store import reads
from server.memory.store.rows import _hydrate
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_point_reads_locate_then_fetch import _full, _selected


@pytest.mark.parametrize(
    ("value", "projection"),
    [
        ('{"who":"ana","until":null}', '{"who":"ana"}'),
        ('{"who":"ana","extra":{}}', '{"who":"ana"}'),
        ('{"until":null}', "{}"),
        ('"Tuesdays."', "{}"),
        ("0", "{}"),
        ("false", "{}"),
    ],
)
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_citation_token_matches_point_read(
    monkeypatch: pytest.MonkeyPatch, value: str, projection: str, authority: str
) -> None:
    row = {**_full(), "value": value, "value_json": projection}
    if authority == "postgres":
        row["value_json"] = "{}"
    revision = {
        **{k: v for k, v in row.items() if k not in ("value", "value_json")},
        "id": row["memory_id"],
        "value_len": len(value),
        "sensitivity": "",
        "redacted": False,
    }

    def selected(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["org"] == "o" and params["ns"] == "n"
        assert params["keys"] == [("a", "u", "s", "k")]
        assert params["max"] == len(value)
        return [{k: v for k, v in row.items() if k in _selected(sql)}]

    ch = RecordingCH().on("AS id", [revision]).on("FROM loom.memory FINAL", selected)

    async def heads(keys: list[Any]) -> dict[Any, Any]:
        assert keys == [("o", "n", "a", "u", "s", "k")]
        return {keys[0]: {**row, "redacted_at": None}}

    monkeypatch.setattr(reads.pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(reads.pg_memory, "heads_by_keys", heads)
    cited = await reads.live_revisions(
        "o",
        "n",
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[("a", "u", "s", "k")],
        hash_max_bytes=len(value),
        ch=ch,
    )
    assert cited[0]["content_sha256"] == served_sha256(_hydrate(row))
    assert _hydrate(row).value == json.loads(value)
    expected = json.loads(projection if authority == "clickhouse" and projection != "{}" else value)
    assert cited[0]["content_sha256"] == served_content_sha256(expected)
    assert "value" not in cited[0] and "value_json" not in cited[0]


@pytest.mark.parametrize("reason", ["high", "over_budget", "disabled", "revised"])
async def test_citation_keeps_revision_and_hash_disclosure_limits(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    row = {**_full(), "value": '{"who":"ana","until":null}', "value_json": '{"who":"ana"}'}
    revision = {
        **{k: v for k, v in row.items() if k not in ("value", "value_json")},
        "id": row["memory_id"],
        "value_len": len(row["value"]),
        "sensitivity": "high" if reason == "high" else "",
        "redacted": False,
    }
    changed = {**row, "version": row["version"] + 1}
    ch = RecordingCH().on("AS id", [revision]).on("FROM loom.memory FINAL", [changed])
    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    budget = 0 if reason == "disabled" else len(row["value"]) - (reason == "over_budget")
    cited = await reads.live_revisions(
        "o",
        "n",
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[("a", "u", "s", "k")],
        hash_max_bytes=budget,
        ch=ch,
    )
    assert cited[0]["content_sha256"] == "" and cited[0]["version"] == row["version"]
    assert len(ch.calls) == (2 if reason == "revised" else 1)
