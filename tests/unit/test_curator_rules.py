"""A team maintenance rule selects only live, bounded and reversible actions."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from loom import curator_run as review
from loom.curator_rules import Rules

_SCOPE = {"org": "o", "namespace": "team", "key_prefix": "alerts/", "actions": ["episodic"]}
_NOW = datetime(2025, 1, 2, tzinfo=UTC)


def rules(**fields: Any) -> Rules:
    return Rules.read(json.dumps({**_SCOPE, **fields}))


@pytest.mark.parametrize(
    "bad",
    [
        {"key_prefix": ""},
        {"key_prefix": "*"},
        {"unknown": True},
        {"actions": ["accept"]},
        {"actions": ["merge"]},
        {"actions": ["rotate"]},
        {"pin_sessions": True},
        {"pin_days": 31},
        {"pin_cap": 6},
        {"expiry_days": 0},
        {"max_changes": 101},
        {
            "conversions": {
                "another/key": {"destination": {"gotcha": "bad"}, "content_sha256": "a" * 64}
            }
        },
    ],
)
def test_invalid_rule_is_never_a_wider_rule(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        rules(**bad)


def test_duplicate_fields_are_ambiguous() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        Rules.read('{"actions":[],"actions":["direct"]}')


async def test_wrong_team_stops_before_reading() -> None:
    agent = SimpleNamespace(org="other", namespace="team", call=AsyncMock())
    with pytest.raises(ValueError, match="another org"):
        await review.run(agent, now=_NOW, rules=rules(), apply=True)
    agent.call.assert_not_called()


@pytest.mark.parametrize("apply", [False, True])
async def test_scoped_sweep_previews_each_change_and_saves_receipts(apply: bool) -> None:
    rows = []
    for key in ("alerts/a", "alerts/b", "alerts/file", "alerts/verified", "alerts/pin", "other/c"):
        rows.append(
            {
                **review.SHARED,
                "agent": "agent",
                "memory_id": key,
                "memory_key": key,
                "memory_type": "episodic",
                "content_sha256": "a" * 64,
                "version": 12,
                "status": "active",
                "verified_by": "reviewer" if key.endswith("verified") else "",
                "verification": "none",
                "pinned": key.endswith("pin"),
                "expires_at": None,
                "sensitivity": "",
                "files": ["src/a"] if key.endswith("file") else [],
            }
        )
    writes = []
    previews = []

    async def call(op: str, body: dict[str, Any] | None = None) -> Any:
        if op == "memory.apply":
            assert body is not None and body["action"] == "expire"
            key = body["target"]["rows"][0]["memory_key"]
            assert body["expire"] == {"ttl_seconds": 21 * 86400, "on_expire": "demote"}
            (previews if body["dry_run"] else writes).append(key)
            return {
                "rows": [
                    {
                        "memory_id": key,
                        "version": 13,
                        "verified": False,
                        "pinned": False,
                        "has_files": False,
                        "status": "would_apply" if body["dry_run"] else "applied",
                    }
                ]
            }
        if op == "memory.proposals":
            assert body and body["prefix"] == "alerts/"
            return {"proposals": []}
        return {
            "namespace.get": {"found": True, "active": True, "kind": "memory", "namespace": "team"},
            "curator.status": {"primer": {"unavailable": True}},
            "namespace.guide_get": {"revision": 4},
            "stewardship.list": {"counts": {}},
            "memory.search_trace_log": {"rows": []},
            "memory.list": {"entries": rows},
            "memory.history": {"rows": []},
            "memory.get": {"found": True, **rows[0]},
        }[op]

    report = await review.run(
        SimpleNamespace(org="o", namespace="team", call=call),
        now=_NOW,
        rules=rules(max_changes=1, expiry_days=21),
        apply=apply,
    )
    assert previews == ["alerts/a", "alerts/b"] and writes == (["alerts/a"] if apply else [])
    assert report["selected"] == 1 and report["held"] == 1
    message = review.summary(report)
    assert "alerts" not in message and "local report" in message
    assert ("--recover" in message) == apply
    if apply:
        assert report["items"][0]["saved_version"] == "13"
        assert report["review"][0]["rule_reason"] == "Reached the change limit"
    else:
        assert [i["selected"] for i in report["items"]] == [True, False]
        with pytest.raises(ValueError, match="--rules"):
            await review.run(
                SimpleNamespace(org="o", namespace="team", call=call),
                now=_NOW,
                plan=report,
                apply=True,
            )
        assert not writes


def test_only_explicit_destinations_follow_a_pin_and_rotation_respects_scope() -> None:
    key = "alerts/db"
    change = {"content_sha256": "a" * 64, "destination": {"files": ["src/db.py"]}}
    policy = rules(actions=["pin", "rotate"], conversions={key: change})
    item = {"memory_key": key, "action": "convert", "content_sha256": "b" * 64}
    assert policy.select(item)
    item["content_sha256"] = "a" * 64
    assert not policy.select(item)
    assert item["destination"] == change["destination"]
    assert policy.select(
        {"action": "pin", "memory_key": key, "replace": {"memory_key": "team/other"}}
    )
    for action in ("accept", "merge", "trial", "reject"):
        assert policy.select({"action": action, "memory_key": key})


def test_rotation_respects_a_smaller_pin_budget() -> None:
    pins = [{"memory_id": "a", "action": "keep", "runs": 1}]
    target = {"memory_id": "b", "action": "pin", "sessions": 4, "runs": 5}
    assert review._rotation([*pins, target], 1, 1) == [{**target, "replace": pins[0]}]
