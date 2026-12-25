"""The table reader trims a row's links and facets to the bounds the put keeps
(`source_worker/loom_source_worker/readers/table.py`'s `PUT_*`, from
`server/knowledge/domain/entry_links.py`): the two hold the same numbers, so a row the
worker trimmed is never refused by the put for a bound the worker does not know."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.knowledge.domain import entry_links
from tests.unit._module_assignments import assigned

_WORKER = Path(__file__).resolve().parents[2] / "source_worker/loom_source_worker/readers/table.py"
_PAIRS = (
    ("PUT_LINKS_MAX", "ENTRY_LINKS_MAX"),
    ("PUT_FACETS_MAX", "ENTRY_FACETS_MAX"),
    ("PUT_FACET_VALUES_MAX", "ENTRY_FACET_VALUES_MAX"),
    ("PUT_FACET_NAME_CHARS_MAX", "FACET_NAME_CHARS_MAX"),
    ("PUT_FACET_VALUE_CHARS_MAX", "FACET_VALUE_CHARS_MAX"),
)


@pytest.mark.parametrize(("worker", "server"), _PAIRS)
def test_the_worker_trims_entries_to_the_bounds_the_put_keeps(worker: str, server: str) -> None:
    """Fails when the worker's bound drifts from the put's: over it, every put that fills
    the worker's bound is refused whole; under it, entries the put keeps are dropped."""
    assert ast.literal_eval(assigned(_WORKER, worker)) == getattr(entry_links, server)
