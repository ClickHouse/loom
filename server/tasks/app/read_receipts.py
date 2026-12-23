"""run.get as the op serves it: with a read receipt for each decision it lists.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handler is wrapped here and
the op is declared with it. A decision recorded under the run is a memory row, and its
receipt names the version of the live row it was read from, 0 where none was read
(`run_decision_items`). The `run_id` of
the request names the run read, not the run the caller reads in, so the receipts take
the run the request is bound to (`reads_run`): a run read on the dashboard is not served
its own decisions.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from server.memory.app.read_receipts import records_receipts, run_decision_items
from server.memory.domain.read_receipts import RECEIPT_COVERAGE_MIGRATION, Item
from server.tasks.app.run import handle_run_get


def run_get_items(input: Any, out: Any) -> list[Item]:
    """run.get: each decision recorded under the run (`decisions`, at most 50), in its
    own namespace or the run's."""
    run = SimpleNamespace(namespace=input.namespace, decisions=out.decisions)
    return run_decision_items([run])


receipted_run_get = records_receipts(
    run_get_items, required_from=RECEIPT_COVERAGE_MIGRATION, reads_run=True
)(handle_run_get)
