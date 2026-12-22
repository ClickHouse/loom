"""Only the inventory builds what an adapter posts: a `Rendered` needs the seal, and the
seal is named in `renderer/ir.py`, which makes it, and `inventory.py`, which uses it."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from loom_chat_app import inventory
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.renderer import ir

CHAT_APP = Path(__file__).resolve().parents[1]
FIELDS: dict[str, Any] = {
    "entry": "answer",
    "place": "thread",
    "body": {"text": "posted around the inventory"},
    "text": "posted around the inventory",
    "vars": {},
}


@pytest.mark.parametrize("seal", [{}, {"_sealed": None}, {"_sealed": object()}])
def test_a_rendered_payload_needs_the_seal(seal: dict[str, object]) -> None:
    with pytest.raises(TypeError, match="post only inventory payloads"):
        ir.Rendered(**FIELDS, **seal)


async def test_an_adapter_renders_a_payload_and_posts_only_a_sealed_one() -> None:
    platform = MemoryPlatform()
    doc = inventory.document("answer", {"answer": "Deploys freeze on Fridays."})
    payload = platform.render(doc)
    assert isinstance(payload, ir.Payload)
    with pytest.raises(TypeError, match="post only inventory payloads"):
        await platform.post(Target("channel-1", ""), payload, metadata={})  # type: ignore[arg-type]
    assert platform.posts == []


def test_only_the_ir_and_the_inventory_name_the_seal() -> None:
    naming: set[str] = set()
    for path in [*(CHAT_APP / "loom_chat_app").rglob("*.py"), *(CHAT_APP / "tests").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            named = (
                (isinstance(node, ast.Name) and node.id == "_SEAL")
                or (isinstance(node, ast.Attribute) and node.attr == "_SEAL")
                or (isinstance(node, ast.alias) and node.name == "_SEAL")
            )
            if named:
                naming.add(path.relative_to(CHAT_APP).as_posix())
    assert naming == {"loom_chat_app/renderer/ir.py", "loom_chat_app/inventory.py"}
