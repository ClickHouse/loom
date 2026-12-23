"""What a user erasure writes over the `args` map of a request ledger row: `<erased>` over
every entry that names or digests what the call addressed, on the request side and the
result side, and nothing over a count, a flag, a mode or the id of a registered source."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from server.erasure.domain.scopes import ERASED
from server.erasure.store import steps_memory as memory_steps
from server.memory.api.models_crud import MemorySetOutput
from server.observability.event_args import (
    COUNTED_KEYS,
    IDENTIFIER_KEYS,
    IDENTITY_KEYS,
    RESULT_PREFIX,
    TEXT_KEYS,
    UNPLACED_ROW_KEYS,
    project_args,
    project_result,
)
from server.operations.registry import OPERATIONS_BY_NAME
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_KEY, _PREFIX, _VALUE, _QUERY, _ADDRESS = (
    "notes/one",
    "notes/",
    "plain text",
    "find notes",
    "doc://team/one",
)
_MEMORY_ID = "0b0e5a36-58f0-4b55-9a1c-3f3a1b2c4d5e"
# What the calls send and are answered, the tags as one entry of a row holds them.
_SENT = (_KEY, _PREFIX, _VALUE, _QUERY, _ADDRESS, "a,b", _MEMORY_ID)

_CALLS: dict[str, dict[str, Any]] = {
    "memory.set": {"memory_key": _KEY, "value": _VALUE, "tags": ["a", "b"]},
    "memory.get": {"memory_key": _KEY},
    "memory.search": {"query": _QUERY, "top_k": 5},
    "memory.list": {"prefix": _PREFIX},
    "knowledge.get": {"source_uri": _ADDRESS},
}


def _args(op: str, user_id: str) -> dict[str, str]:
    """The `args` map of one call of `op`, as the projections of the ledger build it."""
    identity = {"org": "org-a", "namespace": "team", "agent": "api", "user_id": user_id}
    args = project_args({**identity, **_CALLS[op]}, OPERATIONS_BY_NAME[op].input_model)
    if op == "memory.set":
        answer = MemorySetOutput(
            version=3,
            memory_id=_MEMORY_ID,
            content_sha256=hashlib.sha256(_VALUE.encode()).hexdigest(),
            status="active",
            namespace="team",
            memory_key=_KEY,
        )
        args |= project_result(answer, op_name=op)
    return args


def _row(op: str, *, org: str = "org-a", user_id: str = "u1") -> dict[str, Any]:
    return event_row(
        org=org,
        namespace="team",
        agent="api",
        user_id=user_id,
        operation=op,
        request_id=f"{org}/{user_id}/{op}",
        memory_key=_CALLS[op].get("memory_key", ""),
        args=_args(op, user_id),
    )


async def _rows(kept: KeptCH) -> dict[str, dict[str, Any]]:
    rows = await kept.query_all(
        "SELECT * FROM (SELECT * FROM loom.agent_events UNION ALL "
        "SELECT * FROM loom.agent_events_private) ORDER BY request_id"
    )
    return {r["request_id"]: r for r in rows}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_what_each_row_addressed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row a user erasure selects keeps, in any column, a key, a prefix, an
    address, a tag or an id its call sent or was answered, or a SHA-256 of one; when a
    count, a flag or a status of that row is rewritten or an empty entry is filled; or when
    a row of another user or another org changes."""
    rows = [_row(op) for op in _CALLS]
    others = [_row("memory.set", user_id="u2"), _row("memory.set", org="org-b")]
    kept = KeptCH(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    kept.create(insert_sql("loom.agent_events", [*rows[:-1], *others]))
    # One row sits in the private stream, which the step rewrites too.
    kept.create(insert_sql("loom.agent_events_private", rows[-1:]))
    before = await _rows(kept)
    assert len(before) == len(rows) + len(others)
    # The projections wrote what the expectations below rewrite.
    sent = before["org-a/u1/memory.set"]["args"]
    assert sent["memory_key"] == sent["out_memory_key"] == _KEY and sent["tags"] == "a,b"
    assert sent["out_duplicate_of"] == "" and sent["out_status"] == "active"

    async def no_spend(ch: Any, where: str, params: dict[str, Any]) -> int:
        return 0

    # The spend rollup's step needs its refreshable view.
    monkeypatch.setattr(memory_steps, "_delete_spend", no_spend)
    assert await memory_steps.scrub_events_by_user("org-a", "u1", ["u1"], ch=kept) == len(rows)  # type: ignore[arg-type]
    after = await _rows(kept)

    erased = {
        "memory.set": {
            "_sha256": ERASED,
            "memory_key": ERASED,
            "tags": ERASED,
            "value": ERASED,
            "out_conflict_verdict": "",
            "out_content_sha256": ERASED,
            "out_dry_run": "false",
            "out_duplicate_of": "",
            "out_memory_id": ERASED,
            "out_memory_key": ERASED,
            "out_noop": "false",
            "out_pinned": "false",
            "out_status": "active",
            "out_version": ERASED,
        },
        "memory.get": {"_sha256": ERASED, "memory_key": ERASED},
        "memory.search": {"_sha256": ERASED, "query": ERASED, "top_k": "5"},
        "memory.list": {"_sha256": ERASED, "prefix": ERASED},
        "knowledge.get": {"_sha256": ERASED, "source_uri": ERASED},
    }
    for op, expected in erased.items():
        row, written = after[f"org-a/u1/{op}"], before[f"org-a/u1/{op}"]
        # The map keeps its keys: only values are rewritten.
        assert row["args"].keys() == written["args"].keys(), op
        assert row["args"] == expected, op
        assert row["user_id"] == ERASED, op
        assert row["memory_key"] == (ERASED if "memory_key" in _CALLS[op] else ""), op
        # Every other column, the cost columns among them, is as written.
        rewritten = ("args", "user_id", "memory_key")
        assert {k: v for k, v in row.items() if k not in rewritten} == {
            k: v for k, v in written.items() if k not in rewritten
        }, op
        stored = json.dumps(row, default=str)
        for value in _SENT:
            digest = hashlib.sha256(value.encode()).hexdigest()
            for found in (value, digest, digest[:16]):
                assert found not in stored, (op, found)
    for request_id in ("org-a/u2/memory.set", "org-b/u1/memory.set"):
        assert after[request_id] == before[request_id], request_id


def test_the_scrub_list_follows_the_classification() -> None:
    """Fails when the list an erasure rewrites lacks a key that names or digests what a
    call addressed, under its own name or the result prefix, or holds a count, a flag, a
    mode, an identity column or the id of a registered source; or when a scrub statement
    lacks a listed name or rewrites an empty entry."""
    listed = set(memory_steps.ARGS_SCRUB_KEYS)
    assert len(listed) == len(memory_steps.ARGS_SCRUB_KEYS)
    for name in (
        "_sha256",
        "value",
        "query",
        "source_uri",
        "prefix",
        "tags",
        "out_memory_key",
        "out_memory_id",
        "out_content_sha256",
        "out_marked_sections",
        "out_document_sections",
        "out_doc_sets",
        "recall_cause",
    ):
        assert name in listed, name
    for name in (
        "source_id",
        "out_source_id",
        "top_k",
        "kind",
        "scope",
        "out_status",
        "out_noop",
        "out_ch_statements",
    ):
        assert name not in listed, name
    for name in UNPLACED_ROW_KEYS | COUNTED_KEYS | IDENTITY_KEYS:
        assert not {name, RESULT_PREFIX + name} & listed, name
    for name in ((IDENTIFIER_KEYS - UNPLACED_ROW_KEYS) | TEXT_KEYS) - {"source_id"}:
        assert {name, RESULT_PREFIX + name} <= listed, name
    for statement in (memory_steps._USER_EVENTS_SCRUB, memory_steps._SPEAKER_EVENTS_SCRUB):
        assert "AND v != ''" in statement
        for name in listed:
            assert f"'{name}'" in statement, name
