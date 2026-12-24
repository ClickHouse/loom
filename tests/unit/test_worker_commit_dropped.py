"""`dropped_elements` on knowledge.source.worker.commit: the elements, by kind, the HTML
conversion of a turn's documents left out so far. Each commit stores the turn's total,
`knowledge.source.list` and `inspect` show it as `sync.dropped_elements` to every viewer
of the namespace (none for a mirrored source), and a kind the converter does not count
is refused. A worker one build behind sends none, and a server one build behind names
the field ignored. The registry, the sync states and the lease table are in memory."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest
from pydantic import create_model

from server.core.errors import LoomServerError
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.source_worker_schedule import DROPPED_KINDS
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as, principal
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

_COMMIT = OPERATIONS_BY_NAME["knowledge.source.worker.commit"]
# The worker package is not installed beside the server's unit tests: it is imported from
# its directory, and needs nothing the server's environment lacks.
_WORKER = Path(__file__).resolve().parents[2] / "source_worker"


def test_the_server_takes_the_kinds_the_converter_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the worker's converter counts a kind the commit refuses, which would
    refuse every commit of a turn that met one, or the server takes a kind no converter
    counts."""
    monkeypatch.syspath_prepend(str(_WORKER))
    converter = importlib.import_module("loom_source_worker.readers.html_text")
    assert converter.DROPPED_KINDS == DROPPED_KINDS
    assert max(map(len, DROPPED_KINDS)) <= 32


def test_each_commit_stores_the_turns_total(world: ops._World) -> None:
    """Fails when a commit does not store its total, when a replayed commit changes it,
    or when a commit without the field (a worker one build behind, or a turn that left
    nothing out) keeps an earlier commit's total."""
    world.assign()
    claim = ops._claim().claim
    ops._commit(claim, 1, dropped_elements={"img": 2})
    assert world.detail()["dropped_elements"] == {"img": 2}
    ops._done(claim, 2, dropped_elements={"img": 3, "script": 1})
    stored = world.detail()
    assert stored["dropped_elements"] == {"img": 3, "script": 1}
    writes = world.state_writes
    ops._done(claim, 2, dropped_elements={"svg": 9})
    assert world.detail() == stored and world.state_writes == writes

    world.tick(ops.INTERVAL)
    ops._done(ops._claim().claim)
    assert world.detail()["dropped_elements"] == {}


def test_a_kind_out_of_the_set_or_over_a_bound_is_refused(world: ops._World) -> None:
    """Fails when a kind the converter does not count, more kinds than it counts, a key
    over 32 characters or a negative count is stored instead of refused with 422, or
    when the refusal echoes the key sent."""
    world.assign()
    claim = ops._claim().claim
    writes = world.state_writes
    with pytest.raises(LoomServerError) as refused:
        ops._done(claim, dropped_elements={"img": 1, "marquee": 1})
    assert refused.value.status_code == 422
    message = refused.value.to_detail()["message"]
    assert message.startswith("dropped_elements: each key one of aside, audio, ")
    assert "marquee" not in message
    for bad in (
        {f"kind_{n}": 1 for n in range(len(DROPPED_KINDS) + 1)},
        {"x" * 33: 1},
        {"img": -1},
    ):
        with pytest.raises(pydantic.ValidationError):
            ops._done(claim, dropped_elements=bad)
    assert world.state_writes == writes
    # Every kind at once lands.
    every = dict.fromkeys(DROPPED_KINDS, 1)
    assert ops._done(claim, dropped_elements=every).status == "ok"
    assert world.detail()["dropped_elements"] == every


def test_list_and_inspect_show_the_counts_to_every_viewer(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer of the namespace is not shown the counts an assigned source's
    last commit stored, when a source no commit counted for shows any, or when a
    mirrored source shows the counts of copies only their lists' readers may know of."""

    async def accepts(org: str, namespace: str) -> None:
        return None

    async def no_plan(org: str, namespaces: list[str]) -> Any:
        return SimpleNamespace(marked=False)

    monkeypatch.setattr(source_ops, "place_refusal", accepts)
    monkeypatch.setattr(source_ops.source_access, "prepare", no_plan)

    async def shown() -> list[Any]:
        with acting_as(principal("viewer", subject="vera", namespaces=(ops.HOME,))):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ops.ORG, namespace=ops.HOME)
            )
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ops.ORG, namespace=ops.HOME, name="notes")
            )
        return [listed.sources[0].sync, inspected.sync]

    world.assign()
    assert [sync.dropped_elements for sync in asyncio.run(shown())] == [{}, {}]
    counted = {"script": 1, "img": 2}
    ops._done(ops._claim().claim, dropped_elements=counted)
    assert [sync.dropped_elements for sync in asyncio.run(shown())] == [counted, counted]

    detail = {"verified_at": ops.START.isoformat(), "dropped_elements": counted}
    mirrored = world.assign("guide", access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    assert source_ops._assigned_sync(mirrored, detail, ops.START).dropped_elements == {}


def _behind() -> Any:
    """The commit op as a server one build behind declares it: without the field."""
    fields: Any = {
        name: (field.annotation, field)
        for name, field in KnowledgeSourceWorkerCommitInput.model_fields.items()
        if name != "dropped_elements"
    }
    model = create_model(
        "KnowledgeSourceWorkerCommitInput",
        __config__=KnowledgeSourceWorkerCommitInput.model_config,
        **fields,
    )
    return dataclasses.replace(_COMMIT, input_model=model)


def test_a_server_one_build_behind_names_the_field_ignored() -> None:
    """Fails when a server without the field refuses a commit that carries it, which
    would end every turn of a worker one build ahead, or answers without naming it in
    `ignored_args`; or when this build names it."""
    args = {
        "org": "acme",
        "namespace": "team",
        "name": "docs",
        "claim": "w1.1.claim",
        "seq": 2,
        "counts": {"listed": 2, "uploaded": 2},
        "dropped_elements": {"img": 2},
    }
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1")
    behind = _behind()
    assert arg_check.named_argument_error(behind, args) is None
    assert arg_check.response_body(behind, args, answer)["ignored_args"] == ["dropped_elements"]
    assert arg_check.named_argument_error(_COMMIT, args) is None
    assert "ignored_args" not in arg_check.response_body(_COMMIT, args, answer)
