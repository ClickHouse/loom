"""The installed package is the SDK adapter, and the example drives those processors."""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
from pathlib import Path
from typing import Any

import pipecat_clickhouse_loom as package
import pytest
from loom import SyncAgent
from loom.integrations import pipecat as sdk_pipecat

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "text_memory.py"


class _Memory:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def set_from_messages(self, messages: list[dict[str, Any]], **kw: Any) -> None:
        self.calls.append((messages, kw))


class _Transport:
    session_protection = None


class _Agent:
    def __init__(self, memory: _Memory) -> None:
        self.memory = memory
        self.transport = _Transport()

    async def automatic_read(
        self, op: str, body: dict[str, Any], **identity: Any
    ) -> dict[str, Any]:
        assert op == "memory.search"
        assert body["query"] == "I prefer aisle seats."
        assert identity["user_id"] == "alice"
        return {
            "results": [
                {
                    "memory_key": "seat",
                    "memory_type": "semantic",
                    "content_excerpt": "I prefer aisle seats.",
                    "distance": 0.1,
                    "similarity": 0.9,
                }
            ],
            "abstain": False,
        }


def _example() -> Any:
    spec = importlib.util.spec_from_file_location("pipecat_clickhouse_loom_text_memory", EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_metadata_names_the_community_package() -> None:
    meta = importlib.metadata.metadata("pipecat-clickhouse-loom")
    assert meta["Name"] == "pipecat-clickhouse-loom"
    assert meta["Version"] == package.__version__ == "0.1.0"
    requires = importlib.metadata.requires("pipecat-clickhouse-loom")
    assert requires is not None
    assert any(item.startswith("clickhouse-loom[pipecat]") for item in requires)


def test_exports_are_the_sdk_adapter() -> None:
    assert package.LoomMemoryService is sdk_pipecat.LoomMemoryService
    assert package.LoomRecallProcessor is sdk_pipecat.LoomRecallProcessor
    assert package.LoomCaptureProcessor is sdk_pipecat.LoomCaptureProcessor
    assert package.__all__ == [
        "LoomCaptureProcessor",
        "LoomMemoryService",
        "LoomRecallProcessor",
    ]


def test_constructor_refusals_stay_the_sdk_ones() -> None:
    with pytest.raises(TypeError, match="loom.Agent"):
        package.LoomMemoryService(object.__new__(SyncAgent))
    with pytest.raises(ValueError, match="top_k"):
        package.LoomMemoryService(_Agent(_Memory()), top_k=0)  # type: ignore[arg-type]


def test_the_example_imports_the_package() -> None:
    text = EXAMPLE.read_text()
    assert "from pipecat_clickhouse_loom import LoomMemoryService" in text
    assert "loom.integrations.pipecat" not in text


def test_example_turn_recalls_and_captures() -> None:
    example = _example()
    memory = _Memory()
    context = asyncio.run(
        example.run_turn(_Agent(memory), user_id="alice", conversation_id="call-1")  # type: ignore[arg-type]
    )
    contents = [
        message.get("content")
        for message in context.get_messages()
        if isinstance(message, dict) and isinstance(message.get("content"), str)
    ]
    assert any(example.FACT in content for content in contents)
    assert example.REPLY in contents
    (messages, kw) = memory.calls[0]
    assert [(message["role"], message["content"]) for message in messages] == [
        ("user", example.FACT),
        ("assistant", example.REPLY),
    ]
    assert kw["user_id"] == "alice"
    assert kw["defer"] is False
    assert str(kw["session_id"]).startswith("pipecat-")
