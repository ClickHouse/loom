"""The chunk id of a path under a seed (`domain.index.chunk_id.chunk_id_for`) lives outside
the extractor modules, so adding it to the store's publication moves no extractor stamp.

`chunker.py` is a module of the chunk stage of the extractor stamp
(`extractor_stamp.STAGE_MODULES`): a change to its code re-chunks every language of every
namespace on a deployment once. The multi-branch store needs the id formula outside a
`Chunk`, and takes it from its own module; `chunker.py` keeps its own copy of the formula,
which `Chunk.chunk_id` computes, and these tests keep the two the same.
"""

from __future__ import annotations

import pathlib

import pytest

from server.code.domain.extract import chunker, extractor_stamp
from server.code.domain.index.chunk_id import chunk_id_for

# The stage stamps of the extractor modules (no grammar versions: the stamps of the code
# alone) on the tree this change was cut from, where a deployment's namespaces record them.
# A namespace re-chunks when its recorded stamp differs from the running one, so a change
# that moves any of these is a fleet-wide re-extraction of that stage and belongs in the
# change that means it. Update the pin in that change, never as a side effect of another.
_STAMPS_OF_THE_EXTRACTOR_TREE = {
    "chunk": "c7fb15c9933c3c30",
    "symbol": "36803848c6ef0232",
    "edge": "ccc60fe3b68d4aec",
    "guard": "eaed5c948219c2f3",
}


def test_the_extractor_stamps_are_the_ones_the_deployed_namespaces_record() -> None:
    here = pathlib.Path(extractor_stamp.__file__).resolve().parent
    assert extractor_stamp.compute_stage_stamps(here, {}) == _STAMPS_OF_THE_EXTRACTOR_TREE


def test_the_id_formula_is_not_part_of_an_extractor_module() -> None:
    assert not hasattr(chunker, "chunk_id_for")
    assert "chunk_id.py" not in extractor_stamp.EXTRACTOR_MODULES


@pytest.mark.parametrize("ordinal", [0, 1, 3])
@pytest.mark.parametrize("scope", ["", "Widget::draw"])
def test_a_chunk_numbers_itself_with_the_formula_the_store_recomputes(
    scope: str, ordinal: int
) -> None:
    chunk = chunker.Chunk(
        path="src/widget.cpp",
        scope=scope,
        kind="function",
        start_line=3,
        end_line=9,
        content="void draw() {}\n",
        ordinal=ordinal,
    )
    assert chunk.chunk_id("code-main") == chunk_id_for(
        "code-main", chunk.path, chunk.scope, chunk.content_hash, chunk.ordinal
    )
    assert chunk_id_for("code-main", "a.c", "", "f" * 64) != chunk_id_for(
        "code-dev", "a.c", "", "f" * 64
    )
