"""The dashboard's words for a derived rule's warning (WARNING_WORDS in
frontend/src/lib/itemLinks.ts) cover each reason `graph.derived_warnings` answers with, no
more and no fewer: a reason the server adds without words fails here rather than reaching a
person as a code."""

from __future__ import annotations

import re
import typing
from pathlib import Path

from server.knowledge.api.models_links import DerivedWarning

WORDS = "frontend/src/lib/itemLinks.ts"
# An entry's reason, at the start of its `[reason, key]` pair.
_REASON = re.compile(r'^  \["([a-z_]+)", ', re.MULTILINE)


def test_each_warning_reason_the_server_answers_has_words() -> None:
    text = (Path(__file__).resolve().parents[2] / WORDS).read_text()
    start = text.index("const WARNING_WORDS")
    keys = set(_REASON.findall(text[start : text.index("\n]);", start)]))
    server = set(typing.get_args(DerivedWarning.model_fields["reason"].annotation))
    missing, extra = sorted(server - keys), sorted(keys - server)
    assert not missing and not extra, (
        f"edit WARNING_WORDS in {WORDS}: missing {missing}, extra {extra}"
    )
