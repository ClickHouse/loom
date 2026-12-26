"""sdk/python/examples/agent_memory.py runs end to end against a scripted server
and deletes what it wrote, even when a step in the middle fails. It registers its new
namespace with no owner, stops when the registration is refused, and registers no
namespace that LOOM_NAMESPACE names."""

from __future__ import annotations

import functools
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from loom import ValidationError

EXAMPLE = Path(__file__).resolve().parents[2] / "sdk/python/examples/agent_memory.py"


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("agent_memory_example", EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REFUSED = {"detail": {"code": "VALIDATION_FAILED", "reason": "owner_unknown"}}


def _install(
    monkeypatch: pytest.MonkeyPatch, *, ask_fails: bool = False, refuse_register: bool = False
) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
    deleted: list[str] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    def server(req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content or b"{}")
        calls.append((op, body))
        if op == "ops.capabilities":
            return httpx.Response(200, json={"ops": [], "build_commit": "test"})
        if op == "namespace.register":
            if refuse_register:
                return httpx.Response(422, json=REFUSED)
            return httpx.Response(200, json={"registered": True})
        if op == "memory.search":
            return httpx.Response(200, json={"results": []})
        if op == "memory.ask":
            if ask_fails:
                return httpx.Response(422, json={"detail": {"code": "VALIDATION_ERROR"}})
            return httpx.Response(200, json={"abstain": True, "memory_keys": []})
        if op == "memory.get":
            return httpx.Response(200, json={"found": False})
        if op == "memory.delete":
            deleted.append(body["memory_key"])
            return httpx.Response(200, json={"tombstoned": True})
        if op == "memory.no_such_op":
            return httpx.Response(404, json={"detail": {"code": "RESOURCE_NOT_FOUND"}})
        if op == "memory.set":
            # A server that applied the write's `labels` says so in `label_checked`.
            return httpx.Response(
                200, json={"memory_key": body["memory_key"], "label_checked": True}
            )
        return httpx.Response(200, json={"memory_key": body.get("memory_key", "")})

    monkeypatch.delenv("LOOM_NAMESPACE", raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "k")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(server)),
    )
    return deleted, calls


@pytest.mark.parametrize("ask_fails", [False, True])
async def test_the_example_deletes_its_memories(
    monkeypatch: pytest.MonkeyPatch, ask_fails: bool
) -> None:
    deleted, calls = _install(monkeypatch, ask_fails=ask_fails)
    example = load_example()
    if ask_fails:
        with pytest.raises(ValidationError):
            await example.main()
    else:
        await example.main()
    assert deleted == list(example.KEYS)
    # What the user said reached Loom from outside it: each write declares `labels: []`.
    sets = [body for op, body in calls if op == "memory.set"]
    assert len(sets) == len(example.KEYS) and all(body["labels"] == [] for body in sets)
    (register,) = [body for op, body in calls if op == "namespace.register"]
    assert register["namespace"].startswith("py-example-")
    assert register["owner_email"] == "" and register["kind"] == "bench"


async def test_a_refused_registration_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted, calls = _install(monkeypatch, refuse_register=True)
    with pytest.raises(ValidationError):
        await load_example().main()
    assert [op for op, _ in calls] == ["ops.capabilities", "namespace.register"]
    assert not deleted


async def test_a_namespace_loom_namespace_names_is_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted, calls = _install(monkeypatch)
    monkeypatch.setenv("LOOM_NAMESPACE", "team")
    example = load_example()
    await example.main()
    assert "namespace.register" not in [op for op, _ in calls]
    assert {body["namespace"] for op, body in calls if "namespace" in body} == {"team"}
    assert deleted == list(example.KEYS)
