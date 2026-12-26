"""The surfaces that cannot run an item's check for whoever reads them: a change in a
derived shadow raises no webhook event and reads no registry, and the pull request block
and the instructions plan read under the `none` ceiling, so neither serves a row whose
label carries items."""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from server.core import label_scope
from server.memory.app import instructions_plan, pr_block
from server.memory.app import webhooks as app
from tests.unit.ch_fake import RecordingCH


def _change(namespace: str) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "version": 1,
    }


async def test_a_change_in_a_shadow_raises_no_event_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_registry() -> Any:
        raise AssertionError("the registry was read")

    monkeypatch.setattr(app, "_fresh_hooks", no_registry)
    ch = RecordingCH().install(monkeypatch)
    assert await app.announce([("memory.written", _change("eng~derived"))]) is False
    assert ch.inserted("memory_webhook_outbox") == []


async def test_only_the_changes_outside_a_shadow_are_announced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hooks() -> Any:
        return {("acme", "eng"): (app.Subscription("wh1", frozenset({"memory.written"})),)}

    monkeypatch.setattr(app, "_fresh_hooks", hooks)
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    ch = RecordingCH().install(monkeypatch)
    changes = [("memory.written", _change("eng~derived")), ("memory.written", _change("eng"))]
    assert await app.announce(changes, actor="user:alice", request_id="r1")  # type: ignore[arg-type]
    rows = ch.inserted("memory_webhook_outbox")
    assert [(r["namespace"], r["webhook_id"]) for r in rows] == [("eng", "wh1")]


@pytest.mark.parametrize(
    ("handler", "body"),
    [
        (pr_block.handle_decision_pr_block, pr_block._pr_block),
        (instructions_plan.handle_instructions_plan, instructions_plan._instructions_plan),
    ],
)
async def test_the_published_surfaces_read_under_the_none_ceiling(
    monkeypatch: pytest.MonkeyPatch, handler: Any, body: Any
) -> None:
    seen: list[tuple[str, str]] = []

    async def probe(inp: Any) -> str:
        params: dict[str, Any] = {}
        scope = label_scope.LabelScope(
            targets=("c",), shadows={"c~derived": (1, 2)}, per_item={"c~derived": frozenset({2})}
        )
        label_scope.namespaces_sql(scope, params)
        seen.append(("ids", str(params["ls_l0"])))
        return "answer"

    monkeypatch.setattr(inspect.getmodule(body), body.__name__, probe)
    assert await handler(object()) == "answer"
    assert seen == [("ids", "[1]")]
    # Outside the handler every readable set is read again.
    params: dict[str, Any] = {}
    label_scope.namespaces_sql(
        label_scope.LabelScope(
            targets=("c",), shadows={"c~derived": (1, 2)}, per_item={"c~derived": frozenset({2})}
        ),
        params,
    )
    assert params["ls_l0"] == [1, 2]
