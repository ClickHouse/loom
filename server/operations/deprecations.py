"""The wire fields an op is retiring or changing, each with the op contract that does it
and what to read instead.

A row is written a release before the change it announces: the gate on pinned contracts
(`scripts/gates/stable_contract_changelog.py`) refuses a contract rise whose breaking
fields have no row in the newest release. Each row is a call with literal arguments, so
the gate reads this module at a release tag with `ast` and never imports an older build.
The operations reference renders the rows (`scripts/codegen/docs_reference.py`).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Literal

Side = Literal["input", "output"]
# deprecated: still served, and going; removed: gone (an input is still accepted and named
# in `ignored_args`); changed: its meaning or type changes.
Status = Literal["deprecated", "removed", "changed"]


@dataclass(frozen=True)
class Deprecation:
    op: str
    # A top-level field of the op's input or output; '' for the whole op. For a route, a
    # whole side that comes or goes is named as the side, such as `event:<name>`.
    field: str
    side: Side
    status: Status
    # The op contract that removes or changes the field.
    contract: int
    # What to use instead, in one present-tense sentence.
    instead: str
    # The nested paths (`written[].x`) a `changed` output row's change removes, when that
    # is all it changes (`stable_contracts.check_bumps` refuses a row whose field changes
    # otherwise too): an answer that still sends them decodes as before, since no client
    # model refuses a field it does not know. Keyword-only, so a row with one argument too
    # many is refused rather than read as one that names `removes`.
    removes: tuple[str, ...] = dataclasses.field(default=(), kw_only=True)


DEPRECATIONS: tuple[Deprecation, ...] = (
    Deprecation(
        "knowledge.get",
        "coverage",
        "output",
        "changed",
        2,
        "`extraction` holds the extraction report; `coverage` becomes the shared coverage block.",
    ),
    Deprecation(
        "knowledge.get",
        "items",
        "output",
        "changed",
        2,
        "Each item's extraction report is under `extraction`; an item's `coverage` goes, and "
        "the answer's `coverage` describes the whole read.",
    ),
    Deprecation(
        "memory.search",
        "explain",
        "input",
        "changed",
        1,
        "`explain: true` keeps each hit's explanation; an unset `explain` is off at every `top_k`.",
    ),
    Deprecation(
        "memory.search",
        "bodies",
        "input",
        "changed",
        1,
        '`bodies: "excerpt"` keeps the excerpt tier; an unset `bodies` serves the write-time '
        "clip at every `top_k`.",
    ),
    # A bot's write that declares nothing after reading nothing is refused on every stable
    # op that labels what it stores, instead of stored unchecked. On a bulk op the
    # `label_unchecked_reason` that goes is a field of each entry's outcome, so its row
    # names the outcome list.
    Deprecation(
        "memory.set",
        "labels",
        "input",
        "changed",
        2,
        "A write under the bot rules (an agent, registered bot, service account, minted or "
        "workload token, or a trusted caller acting for a person through "
        "`X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` "
        "while its run recorded no read is refused 422 `derivation_required`; `labels: []` "
        "declares content from outside Loom.",
    ),
    Deprecation(
        "memory.set",
        "label_unchecked_reason",
        "output",
        "removed",
        2,
        "`label_checked` is true on every stored write: the write this field explains is "
        "refused 422 `derivation_required` instead.",
    ),
    Deprecation(
        "working_memory.set",
        "labels",
        "input",
        "changed",
        2,
        "A write under the bot rules (an agent, registered bot, service account, minted or "
        "workload token, or a trusted caller acting for a person through "
        "`X-Loom-On-Behalf-Of`) that sends no `derived_from_run` or `labels` while its run "
        "recorded no read is refused 422 `derivation_required`; `labels: []` declares content "
        "from outside Loom.",
    ),
    Deprecation(
        "working_memory.set",
        "label_unchecked_reason",
        "output",
        "removed",
        2,
        "`label_checked` is true on every stored write: the write this field explains is "
        "refused 422 `derivation_required` instead.",
    ),
    Deprecation(
        "memory.bulk_set",
        "entries",
        "input",
        "changed",
        2,
        "An entry of a call under the bot rules (an agent, registered bot, service account, "
        "minted or workload token, or a trusted caller acting for a person through "
        "`X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` "
        "while its run recorded no read is refused alone, with `conflict_verdict` "
        "`derivation_required`; `labels: []` declares content from outside Loom.",
    ),
    Deprecation(
        "memory.bulk_set",
        "written",
        "output",
        "changed",
        2,
        "Each entry drops `label_unchecked_reason`, and `label_checked` is true on every "
        "stored one: the entry it explains is refused with `conflict_verdict` "
        "`derivation_required` instead.",
        removes=("written[].label_unchecked_reason",),
    ),
    Deprecation(
        "knowledge.bulk_add",
        "entries",
        "input",
        "changed",
        2,
        "An entry of a call under the bot rules (an agent, registered bot, service account, "
        "minted or workload token, or a trusted caller acting for a person through "
        "`X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` "
        "while its run recorded no read is refused alone, as outcome `refused` with reason "
        "`derivation_required`; `labels: []` declares content from outside Loom.",
    ),
    Deprecation(
        "knowledge.bulk_add",
        "outcomes",
        "output",
        "changed",
        2,
        "Each outcome drops `label_unchecked_reason`, and `label_checked` is true on every "
        "stored entry: the entry it explains is `refused` with reason `derivation_required` "
        "instead.",
        removes=("outcomes[].label_unchecked_reason",),
    ),
)


__all__ = ["DEPRECATIONS", "Deprecation", "Side", "Status"]
