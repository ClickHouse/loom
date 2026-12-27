"""The fleet gate of a native source's new shapes (docs/architecture/rolling-upgrades.md):
an add or update that would store a shape an older build cannot read waits until every
live process runs the migration that teaches it (`machines.fleet_at`).

`gate_of` names the highest migration a call's shapes need, and every caller hands it the
shapes the call would write, never the stored ones alone: the source's items and config
after the call and the option keys it sends. A row keyed on an option fires when the key
is sent, through the option's own `OptionSpec.gate`. A credential's form is gated apart
(`credential_gate`), by the two calls that send one: an add and a rotation.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from server.auth import machines
from server.clients import linear
from server.core import ch
from server.knowledge.domain import kinds, recording_scope
from server.knowledge.domain.access_list import LIST_ORIGIN_MIGRATION
from server.knowledge.domain.media import SOURCE_MEDIA_MIGRATION
from server.knowledge.domain.observed import OBSERVED_MIGRATION
from server.knowledge.domain.sources import (
    BACKFILL_GATED_ABOVE,
    GDRIVE_FORMATS,
    GDRIVE_FORMATS_MIGRATION,
    GDRIVE_MEDIA_KINDS,
    GITHUB_BOARDS_MIGRATION,
    GITHUB_SOURCE_MIGRATION,
    KIND_OPTIONS_MIGRATION,
    LINEAR_APP_CREDENTIAL_MIGRATION,
    LINEAR_ISSUES_MIGRATION,
    MIRRORED_ACCESS,
    NOTION_EXCLUSIONS,
    NOTION_WORKSPACE_MIGRATION,
    OBSERVED_ACCESS,
    SLACK_BACKFILL_MIGRATION,
    SLACK_FOLLOW_MIGRATION,
    SLACK_NAME_RULES_MIGRATION,
    SLACK_SOURCE_MIGRATION,
    fits_id_list,
    follow_item,
    propose_item,
)

# The migration that adds `source_kind`, `items_json` and `secret_enc`: a source stored
# with the legacy `kind` empty waits until every live process runs it.
ITEMS_MIGRATION = 96

# The migration an add's `access` waits for: an older build stores a mirrored source for
# every reader of the namespace, and serves no observed source.
_ACCESS_GATES: Final[Mapping[str, int]] = MappingProxyType(
    {MIRRORED_ACCESS: LIST_ORIGIN_MIGRATION, OBSERVED_ACCESS: OBSERVED_MIGRATION}
)


async def require_fleet(at: int) -> None:
    """`machines.require_fleet` for migration `at`, the gate `gate_of` names; 0 waits for
    nothing."""
    if at:
        await machines.require_fleet(ch.get_client(), at)


def access_gate(access: str | None) -> int:
    """The migration an add sending `access` waits for (`_ACCESS_GATES`); 0 for none."""
    return _ACCESS_GATES.get(access or "", 0)


def gate_of(
    kind: str,
    items: Sequence[Mapping[str, Any]],
    kind_options: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    access: str | None = None,
) -> int:
    """The highest migration the shapes a call would write need; 0 for none. `items` and
    `config` are the source's after the call (held ones included: a removal opens no
    gate), `kind_options` the option keys it sends and `access` the access an add sends
    (`access_gate`)."""
    gates = [access_gate(access)]
    if kind == "github":
        gates.append(GITHUB_SOURCE_MIGRATION)
        if any(i.get("boards") for i in items):
            # `board_rules` waits through its option's own gate, below.
            gates.append(GITHUB_BOARDS_MIGRATION)
    if kind == "linear" and any(
        i.get("type") in ("team", "workspace") or "include" in i for i in items
    ):
        gates.append(LINEAR_ISSUES_MIGRATION)
    if kind == "notion" and any(i.get("type") in ("workspace", *NOTION_EXCLUSIONS) for i in items):
        gates.append(NOTION_WORKSPACE_MIGRATION)
    if kind == "slack":
        gates.append(SLACK_SOURCE_MIGRATION)
        days = config.get("backfill_days")
        if isinstance(days, int) and days > BACKFILL_GATED_ABOVE:
            gates.append(SLACK_BACKFILL_MIGRATION)
        if follow_item(items) is not None:
            gates.append(SLACK_FOLLOW_MIGRATION)
        if propose_item(items) is not None:
            gates.append(SLACK_NAME_RULES_MIGRATION)
    if kind != "recording" and not fits_id_list(kind, [dict(i) for i in items]):
        # Stored with the legacy `kind` empty, which a build without items lists as none.
        gates.append(ITEMS_MIGRATION)
    if kind == "gdrive" and _drive_names(items, config, GDRIVE_FORMATS):
        gates.append(GDRIVE_FORMATS_MIGRATION)
    if kind == "gdrive" and _drive_names(items, config, GDRIVE_MEDIA_KINDS):
        # An older build's listing fails on a kind it does not know, and it transcribes
        # nothing of a source's.
        gates.append(SOURCE_MEDIA_MIGRATION)
    if kind == "recording" and not recording_scope.is_id_list(config):
        # A build before the scope reads any other config as an id list.
        gates.append(recording_scope.gate_of(config))
    if kind_options:
        gates.append(KIND_OPTIONS_MIGRATION)
        for key in kind_options:
            if (found := kinds.option_spec(kind, key)) is not None:
                gates.append(found.gate)
    return max(gates)


def credential_gate(kind: str, credential: str) -> int:
    """The migration a sent credential's form needs; 0 for none. Read only to tell the
    form: the value is never kept or logged here."""
    if kind == "linear" and linear.client_credentials(credential) is not None:
        return LINEAR_APP_CREDENTIAL_MIGRATION
    return 0


def _drive_names(
    items: Sequence[Mapping[str, Any]], config: Mapping[str, Any], kinds_of: Collection[str]
) -> bool:
    """Whether a Drive source's `include` or a filter's `kinds` names a file kind of
    `kinds_of`."""
    named = [*(config.get("include") or ())]
    named.extend(k for i in items if i.get("type") == "filter" for k in i.get("kinds") or ())
    return any(k in kinds_of for k in named)


__all__ = ["ITEMS_MIGRATION", "access_gate", "credential_gate", "gate_of", "require_fleet"]
