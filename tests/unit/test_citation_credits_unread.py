"""No answer carries a citation credit, and only the modules listed here name the credits
table: its writers, its erasure and retention, the citation prior that reads its counts and
the benchmark that labels documents by it. No wire model names it."""

from __future__ import annotations

import re
from typing import Any

from server.core.paths import REPO_ROOT
from server.operations.registry import ALL_OPERATIONS
from tests.unit.tracked_files import tracked

CREDIT = re.compile("credit", re.IGNORECASE)
# Output fields whose name holds "credit" and that carry no citation credit, each with why.
NOT_CITATION_CREDITS = {
    # The memories a decision's outcome credited through the run ledger.
    "memories_credited",
}
NAMES_THE_TABLE = {
    # the store, its one writer, the citation prior that reads its counts
    "server/knowledge/store/citation_credits.py",
    "server/knowledge/app/citation_credits.py",
    "server/knowledge/app/citation_prior.py",
    # the citing calls, and the batch that sends their rows
    "server/knowledge/app/citations.py",
    "server/assistant/app/answer_record.py",
    "server/assistant/app/feedback.py",
    "server/memory/app/read_batch.py",
    # the tables that hold no label of their own
    "server/core/label_scope.py",
    # erasure, its repair and the namespace census
    "server/erasure/store/census.py",
    "server/erasure/store/mutations.py",
    "server/erasure/store/steps_ledgers.py",
    "server/erasure/app/saga_steps.py",
    "server/cli/hygiene.py",
    "server/identity/store/namespace_census.py",
    # retention and the credits counter
    "server/storage/retention_overrides.py",
    "server/observability/metrics.py",
    # the use-labelled document set
    "bench/relied_on_set.py",
    # a move's class of the table: its rows copied unread
    "server/cli/cell_move_inventory.py",
}


def _names(schema: Any) -> set[str]:
    """Every property name of a JSON schema, nested and under `$defs` included."""
    if isinstance(schema, list):
        return set().union(*map(_names, schema)) if schema else set()
    if not isinstance(schema, dict):
        return set()
    props = schema.get("properties")
    own = set(props) if isinstance(props, dict) else set()
    return own.union(*map(_names, schema.values()))


def test_no_output_model_carries_a_credit() -> None:
    carried = {
        (op.name, name)
        for op in ALL_OPERATIONS
        for name in _names(op.output_model.model_json_schema(mode="serialization"))
        if CREDIT.search(name) and name not in NOT_CITATION_CREDITS
    }
    assert not carried, f"an answer carries a credit: {sorted(carried)}"


def test_only_listed_modules_name_the_credits_table() -> None:
    found = {
        path
        for path in tracked("server", "bench")
        if path.endswith(".py") and "citation_credits" in (REPO_ROOT / path).read_text()
    }
    assert found == NAMES_THE_TABLE
    assert not [path for path in found if "/api/" in path]
