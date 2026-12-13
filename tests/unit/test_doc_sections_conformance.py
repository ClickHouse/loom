"""The section split's answer for every document of `tests/fixtures/doc_sections/`,
pinned in its `expected.json`: every copy of `section_split` (the SDK's, the plugin's
port) reads the same files and must give the same sections, offsets and hashes.

`LOOM_UPDATE_DOC_SECTIONS=1` writes the file again from this build. CH-free."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.section_split import hashed_sections

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "doc_sections"
EXPECTED = CORPUS / "expected.json"


def _answers() -> dict[str, list[dict[str, Any]]]:
    out = {}
    for path in sorted(CORPUS.glob("*.md")):
        # Bytes as stored: a CRLF document keeps its `\r`.
        text = path.read_bytes().decode("utf-8")
        out[path.name] = [
            {**dataclasses.asdict(s), "path": list(s.path)} for s in hashed_sections(text)
        ]
    return out


def test_every_corpus_document_splits_as_pinned() -> None:
    answers = _answers()
    if os.environ.get("LOOM_UPDATE_DOC_SECTIONS") == "1":
        EXPECTED.write_text(json.dumps(answers, indent=2, ensure_ascii=False) + "\n")
        pytest.skip("expected.json written")
    assert answers == json.loads(EXPECTED.read_text(encoding="utf-8"))


def test_the_corpus_covers_each_rule() -> None:
    answers = json.loads(EXPECTED.read_text(encoding="utf-8"))
    sections = [s for doc in answers.values() for s in doc]
    assert any(s["path"] == [] for s in sections)  # a preamble
    assert any(s["subtree_sha256"] for s in sections)  # an empty-bodied heading
    assert any(s["ordinal"] == 2 for s in sections)  # same-path siblings
    assert any(s["anchor_id"] for s in sections)  # an explicit {#id}
    assert all(s["path"] != ["title: Billing"] for s in sections)  # no frontmatter heading
