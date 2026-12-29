"""One call of each op that stores content, as `test_label_store_ops.py` makes it after
its bot's run read a restricted namespace and `test_per_item_store_census.py` after a
person read a copy whose list leaves a reader out, and where the head row it stores is
found; and the test that covers each op that ingests content.

`tests/unit/test_label_derivation_census.py` holds both tables to the ops' marks: an op
marked `stores_content` or `ingest` without a case here fails it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from server.memory.domain.import_keys import import_key

AGENT = "a"
TEXT = "Standup moved to nine on Mondays."
BLOCK = "notes-block"


@dataclass(frozen=True)
class StoreCase:
    """`body` (without org and namespace), sent after each `(op, body)` of `before`; the
    stored head is the row of `table` whose `column` is `value`; `answer` is the part of
    the reply that carries `label_checked` and `input_namespaces`, and `written` the part
    that carries the stored row's `withheld` where that is another part."""

    body: dict[str, Any]
    table: str
    column: str
    value: str
    answer: Callable[[dict[str, Any]], dict[str, Any]] = lambda reply: reply
    before: tuple[tuple[str, dict[str, Any]], ...] = field(default_factory=tuple)
    written: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def stored(self, reply: dict[str, Any]) -> dict[str, Any]:
        """The part of `reply` that says how the row was stored (its `withheld`)."""
        return (self.written or self.answer)(reply)


def _first(rows: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda reply: dict(reply[rows][0])


STORE_CASES: dict[str, StoreCase] = {
    "memory.set": StoreCase(
        {"agent": AGENT, "memory_key": "standup", "value": TEXT},
        "loom.memory",
        "memory_key",
        "standup",
    ),
    "memory.pin": StoreCase(
        {"agent": AGENT, "memory_key": "standup-pinned", "value": TEXT},
        "loom.memory",
        "memory_key",
        "standup-pinned",
    ),
    "memory.bulk_set": StoreCase(
        {"agent": AGENT, "entries": [{"memory_key": "standup-bulk", "value": TEXT}]},
        "loom.memory",
        "memory_key",
        "standup-bulk",
        _first("written"),
    ),
    "memory.import": StoreCase(
        {"agent": AGENT, "entries": [{"value": TEXT}]},
        "loom.memory",
        "memory_key",
        import_key(TEXT),
        _first("results"),
    ),
    "knowledge.upsert": StoreCase(
        {"source_uri": "notes/standup.md", "content": f"# Standup\n\n{TEXT}\n"},
        "loom.documents",
        "source_uri",
        "notes/standup.md",
    ),
    "knowledge.bulk_add": StoreCase(
        {"entries": [{"source_uri": "notes/bulk.md", "content": f"# Bulk\n\n{TEXT}\n"}]},
        "loom.documents",
        "source_uri",
        "notes/bulk.md",
        _first("outcomes"),
        # A written entry answers how it was stored on its `written` row.
        written=_first("written"),
    ),
    "working_memory.set": StoreCase(
        {"agent": AGENT, "block_key": BLOCK, "content": TEXT},
        "loom.working_memory",
        "block_key",
        BLOCK,
    ),
    "working_memory.append": StoreCase(
        {"agent": AGENT, "block_key": f"{BLOCK}-appended", "addition": TEXT},
        "loom.working_memory",
        "block_key",
        f"{BLOCK}-appended",
    ),
    "working_memory.replace": StoreCase(
        {"agent": AGENT, "block_key": f"{BLOCK}-replaced", "old": "nine", "new": "ten"},
        "loom.working_memory",
        "block_key",
        f"{BLOCK}-replaced",
        before=(
            (
                "working_memory.set",
                {"agent": AGENT, "block_key": f"{BLOCK}-replaced", "content": TEXT},
            ),
        ),
    ),
}

# Each op that ingests content -> the test of its implicit declaration.
INGEST_CASES: dict[str, str] = {
    "knowledge.source.worker.put": "test_label_ingest.py",
    "knowledge.source.worker.put_batch": "test_label_ingest.py",
}
