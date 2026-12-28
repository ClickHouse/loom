"""A server a release behind, whose `knowledge.get` takes no `links`, names the field in
`ignored_args` and answers no graph; a client sees that the links were not read."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import create_model

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.arg_check import ignored_block


def test_a_build_without_links_names_them_ignored() -> None:
    fields: dict[str, Any] = {
        name: (f.annotation, f)
        for name, f in KnowledgeGetInput.model_fields.items()
        if name != "links"
    }
    before = create_model("KnowledgeGetInputBefore", **fields)  # type: ignore[call-overload]
    args = {"org": "acme", "namespace": "pub", "source_uri": "docs/a.md", "links": {"depth": 1}}

    op = OPERATIONS_BY_NAME["knowledge.get"]

    assert ignored_block(replace(op, input_model=before), args)["ignored_args"] == ["links"]
    assert ignored_block(op, args) == {}
