"""Approval casts and bounded reads of selected decision revisions."""

from __future__ import annotations

import json
from typing import Any

from tests.analyzer.cases._common import AGENT, NS, ORG
from tests.analyzer.corpus import Case, RecordingCH


def _cast_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    if "arrayJoin" not in sql:
        return []
    return [
        {
            "raw": raw,
            "raw_json": native,
            "served": native if raw == "imported" else '{"v":["true","1"]}',
        }
        for raw, native in params["values"]
    ]


async def _approval_tokens(ch: RecordingCH, combo: dict[str, Any]) -> None:
    from server.memory.store.content_tokens import approval_rows, write_hashes

    await write_hashes([{"v": [True, "1"]}], ch=ch, legacy=combo["legacy"])
    await approval_rows(
        [{"value": "imported", "value_json": json.dumps({"keep": 1}), "status": "active"}], ch=ch
    )


async def _selected_token(ch: RecordingCH, combo: dict[str, Any]) -> None:
    from server.memory.store.reads import selected_hashes

    await selected_hashes(
        ORG,
        [
            {
                "namespace": NS,
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k",
                "version": 1,
            }
        ],
        ch=ch,
    )


def cases() -> list[Case]:
    return [
        Case(
            "memory.approval_tokens",
            "server.memory.store.content_tokens",
            _approval_tokens,
            axes={"memory_content_hash_mode": ("projection", "complete"), "legacy": (False, True)},
            rows=_cast_rows,
        ),
        Case("memory.selected_decision_token", "server.memory.store.reads", _selected_token),
    ]
