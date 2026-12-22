"""Every `loom call` example in a fenced block of the pages below builds its body as `loom
call` does (`loom.cli_fields.build_body`), and the op's input model accepts that body."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest
from loom.cli_fields import FieldError, build_body

from server.operations.registry import OPERATIONS_BY_NAME

ROOT = Path(__file__).resolve().parents[2]
PAGES = (
    "docs/features/knowledge.md",
    "docs/features/unified-search.md",
    "docs/guides/source-profiles.md",
)
# The `loom call` options that take a value, and those that take none.
VALUED = frozenset(
    {"--data", "--org", "--namespace", "--profile", "--server", "--method", "--run-id"}
)
SWITCHES = frozenset({"--show-request-id", "--list"})


def examples(page: str) -> list[str]:
    """The `loom call` lines of `page`'s fenced blocks, each continuation joined."""
    path = ROOT / page
    if not path.exists():
        return []
    found: list[str] = []
    fenced, held = False, ""
    for line in path.read_text().splitlines():
        text = line.strip()
        if text.startswith("```"):
            fenced, held = not fenced, ""
            continue
        if not fenced or not (held or text.startswith("loom call ")):
            continue
        held = f"{held} {text}".strip()
        if held.endswith("\\"):
            held = held[:-1].rstrip()
            continue
        found.append(held)
        held = ""
    return found


def body(line: str) -> tuple[str, dict[str, Any]]:
    """The op a line calls and the body it sends, with the org and namespace filled."""
    words = shlex.split(line)[2:]
    op, tokens, options = words[0], [], {}
    rest = iter(words[1:])
    for word in rest:
        if word in VALUED:
            options[word] = next(rest)
        elif word not in SWITCHES:
            tokens.append(word)
    data = json.loads(options["--data"]) if "--data" in options else None
    sent = build_body(op, tokens, data)
    return op, {"org": "acme", "namespace": options.get("--namespace", "pub"), **sent}


CASES = [line for page in PAGES for line in examples(page)]


def test_the_pages_hold_the_links_example() -> None:
    assert (
        "loom call knowledge.get source_uri=<uri> links.relations=fixes links.direction=out"
        in CASES
    )


@pytest.mark.parametrize("line", CASES)
def test_an_example_builds_a_body_its_op_accepts(line: str) -> None:
    op, sent = body(line)
    OPERATIONS_BY_NAME[op].input_model.model_validate(sent)


def test_an_object_field_sent_as_text_is_refused() -> None:
    with pytest.raises(FieldError):
        body("""loom call knowledge.get source_uri=<uri> links='{"depth": 2}'""")
