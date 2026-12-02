"""The coding plugins ask `context.pack` for its sections in two requests: the session
primer's (`PRIMER_SECTIONS`) and the prompt recall's (`RECALL_SECTIONS`). Between them
they name every section of the op, so a section added to the op is given to one of them."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from server.memory.api.models_context import ContextPackInput

_LIB = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin" / "lib"


def _names(module: str, constant: str) -> list[str]:
    found = re.search(
        rf"^export const {constant} = \[(.*?)\];", (_LIB / module).read_text(), re.M | re.S
    )
    assert found, f"{module} exports no {constant}"
    return re.findall(r'"([a-z_]+)"', found.group(1))


def test_the_primer_and_the_recall_name_every_pack_section_between_them() -> None:
    primer = _names("session-start.mjs", "PRIMER_SECTIONS")
    recall = _names("prompt-recall.mjs", "RECALL_SECTIONS")
    (section,) = get_args(ContextPackInput.model_fields["only_sections"].annotation)

    assert recall == ["memories", "decisions", "procedures"]
    assert not set(primer) & set(recall)
    assert len(set(primer)) == len(primer)
    assert sorted(primer + recall) == sorted(get_args(section))
