"""The message inventory: what `messages.yaml` may hold, and how an entry is rendered."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib import resources

import pytest
import yaml
from loom_chat_app import inventory
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.inventory import InventoryError
from loom_chat_app.renderer import ir

ENTRY = """
- id: greeting
  trigger: a test
  visibility: thread
  template:
    - text: "Hello {name}."
  example: {name: "Ada"}
"""


@dataclass
class Recording(MemoryPlatform):
    """The in-memory platform, keeping each document it rendered and what it returned."""

    rendered: list[tuple[ir.Document, ir.Payload]] = field(default_factory=list)

    def render(self, doc: ir.Document) -> ir.Payload:
        payload = ir.Payload({"blocks": [n.text for n in doc.nodes]}, "fallback", omitted=3)
        self.rendered.append((doc, payload))
        return payload


def test_the_packaged_file_is_a_list_and_each_example_renders() -> None:
    text = resources.files("loom_chat_app").joinpath("messages.yaml").read_text(encoding="utf-8")
    assert isinstance(yaml.safe_load(text), list)
    assert {"answer", "lost_answer"} <= inventory.ids()
    for entry in inventory.load().values():
        rendered = inventory.render(MemoryPlatform(), entry.id, entry.example)
        assert (rendered.entry, rendered.place, rendered.vars) == (
            entry.id,
            entry.visibility,
            entry.example,
        )


def test_an_entry_fills_its_vars_into_its_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = inventory.parse(
        """
- id: answered
  trigger: a test
  visibility: thread
  template:
    - markdown: "{answer}"
    - context: "Request {request_id}, {{literal}}"
  example: {answer: "Deploys freeze on Fridays.", request_id: "req-1"}
- id: fixed
  trigger: a test
  visibility: private
  template:
    - text: "Nothing to fill."
"""
    )
    assert entries["fixed"].example == {}
    monkeypatch.setattr(inventory, "load", lambda: entries)
    answered = {"answer": "Deploys freeze on Fridays.", "request_id": "req-1"}
    assert inventory.document("answered", answered) == ir.Document(
        "answered",
        "thread",
        (ir.Markdown("Deploys freeze on Fridays."), ir.Context("Request req-1, {literal}")),
        answered,
    )
    assert inventory.document("fixed", {}) == ir.Document(
        "fixed", "private", (ir.Text("Nothing to fill."),), {}
    )


@pytest.mark.parametrize(
    ("text", "fault"),
    [
        (ENTRY + ENTRY, "the id greeting appears twice"),
        (ENTRY.replace("text:", "image:"), "0.template.0.image.[key]"),
        (ENTRY.replace('{name: "Ada"}', "{}"), "the example names exactly the template's vars"),
        (ENTRY.replace('"Ada"}', '"Ada", unused: "x"}'), "exactly the template's vars"),
        (ENTRY.replace("{name}", "{name!r}"), "{name} is not a plain var"),
        (ENTRY.replace("{name}", "{}"), "{} is not a plain var"),
        (ENTRY.replace("visibility: thread", "visibility: everyone"), "0.visibility"),
        (ENTRY.replace("id: greeting", "id: Greeting"), "0.id"),
        (ENTRY.replace("trigger: a test", "trigger: a test\n  colour: red"), "0.colour"),
        ("greeting: {}", "messages refused at the top"),
        ("- [", "not valid YAML"),
    ],
)
def test_a_faulty_messages_file_is_refused(text: str, fault: str) -> None:
    with pytest.raises(InventoryError, match="^messages refused") as refused:
        inventory.parse(text)
    assert fault in str(refused.value)


def test_an_unknown_entry_or_a_missing_var_is_refused() -> None:
    with pytest.raises(InventoryError, match="no message entry nope"):
        inventory.render(MemoryPlatform(), "nope", {})
    with pytest.raises(InventoryError, match="entry lost_answer needs request_id"):
        inventory.render(MemoryPlatform(), "lost_answer", {"answer": "x"})


def test_render_seals_the_payload_the_adapter_returned() -> None:
    adapter = Recording()
    rendered = inventory.render(adapter, "answer", {"answer": "Deploys freeze on Fridays."})
    [(doc, payload)] = adapter.rendered
    assert doc == ir.Document(
        "answer",
        "thread",
        (ir.Markdown("Deploys freeze on Fridays."),),
        {"answer": "Deploys freeze on Fridays."},
    )
    assert isinstance(rendered, ir.Rendered)
    assert (rendered.body, rendered.text, rendered.omitted) == (
        payload.body,
        payload.text,
        payload.omitted,
    )
    assert (rendered.entry, rendered.place, rendered.vars) == (doc.entry, doc.place, doc.vars)
