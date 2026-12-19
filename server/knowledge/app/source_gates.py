"""The fleet gate of a native source's new shapes (docs/architecture/rolling-upgrades.md):
an add or update that would store a shape an older build cannot read waits until every
live process runs the migration that teaches it (`machines.fleet_at`).

`gate_of` names the highest migration a call's shapes need, and every caller hands it the
shapes the call would write, never the stored ones alone: the source's items after the
call and the option keys it sends. A row keyed on an option fires when the key is sent,
through the option's own `OptionSpec.gate`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.auth import machines
from server.core import ch
from server.core.errors import OverloadedError
from server.knowledge.domain import kinds
from server.knowledge.domain.sources import (
    KIND_OPTIONS_MIGRATION,
    SLACK_SOURCE_MIGRATION,
    fits_id_list,
)

# The migration that adds `source_kind`, `items_json` and `secret_enc`: a source stored
# with the legacy `kind` empty waits until every live process runs it.
ITEMS_MIGRATION = 96


async def require_fleet(at: int) -> None:
    """503 `rollout_incomplete` until every live process of every deployment runs
    migration `at`; an unread fleet refuses too. 0 waits for nothing."""
    if at and not await machines.fleet_at(ch.get_client(), at):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


def gate_of(kind: str, items: Sequence[Mapping[str, Any]], kind_options: Mapping[str, Any]) -> int:
    """The highest migration the shapes a call would write need; 0 for none. `items` are
    the source's items after the call (held ones included: a removal opens no gate) and
    `kind_options` the option keys it sends."""
    gates = [0]
    if kind == "slack":
        gates.append(SLACK_SOURCE_MIGRATION)
    if kind != "recording" and not fits_id_list(kind, [dict(i) for i in items]):
        # Stored with the legacy `kind` empty, which a build without items lists as none.
        gates.append(ITEMS_MIGRATION)
    if kind_options:
        gates.append(KIND_OPTIONS_MIGRATION)
        for key in kind_options:
            if (found := kinds.option_spec(kind, key)) is not None:
                gates.append(found.gate)
    return max(gates)


__all__ = ["ITEMS_MIGRATION", "gate_of", "require_fleet"]
