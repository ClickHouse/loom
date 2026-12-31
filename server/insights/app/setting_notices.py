"""Notices beside a setting: what a stored change means, and what holds while a value is
in force. Every sentence is written here once, and each notice carries it as `text`:
the warnings of a change (`settings_changes.change`), the settings list's `notices`
(Deployment settings) and the `settings_notices` line of `loom doctor` read them.

- `receipts_refused_while_replica_down`: `audit_reads_required` covers reads on a
  two-replica self-hosted ClickHouse, where a quorum is both replicas, so every covered
  read is refused while one is down; it names how many are active now.
- `fleet_not_ready`: `audit_reads_required` other than `off` is in force while a live
  process may run a release that ignores it (`setting_gates`), as a value set in a
  process's environment can be, or after a rollback.
- `advice_unavailable`: the replica layout could not be read, so the first notice is
  unknown; or the settings list's reads of the notices failed or ran past their bound, so
  neither the fleet's release nor the layout is known, and the notice says so.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

from server.auth import machines
from server.core import replica_shape
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.core.repo_base import _CHClient
from server.insights.app import setting_gates
from server.settings import AUDIT_READS_REQUIRED_SETTING, settings

log = logging.getLogger(__name__)

REPLICA_DOWN_TEXT = (
    "{setting}={value} on a two-replica self-hosted ClickHouse ({active} of {replicas} "
    "replicas active now): every read it covers is refused while one replica is down, "
    "because its receipts need both replicas. Add a third replica in a third zone, or use "
    "shared storage, to keep serving through one replica's loss."
)
SHAPE_UNREAD_TEXT = (
    "{setting}={value}: the ClickHouse replica layout could not be read, so whether one "
    "replica's loss refuses every read it covers is not known."
)
NOTICES_UNREAD_TEXT = (
    "{setting}={value}: its notices could not be read, so whether every live process runs "
    "the release that applies it, and whether one replica's loss refuses every read it "
    "covers, are not known."
)
FLEET_TEXT = (
    "{setting}={value} is in force, and not every live process is known to run the "
    "release that applies it: an older one serves as if it were not set. Finish the "
    "rollout."
)


async def advise(
    name: str,
    *,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The notices of a stored change of setting `name`, from its row before and after:
    `audit_reads_required` set to a value other than "off" reads the replica layout and
    answers `receipts_refused_while_replica_down` on two self-hosted replicas, or
    `advice_unavailable` when the layout cannot be read. Any other change reads nothing and
    answers []."""
    if name != AUDIT_READS_REQUIRED_SETTING or before is None or after is None:
        return []
    if after["value"] == "off":
        return []
    was = {"previous": before["value"], "previous_source": before["source"]}
    return [{**notice, **was} for notice in await _receipt_layout(name, after["value"], ch)]


async def standing(
    ch: _CHClient | None = None, *, in_force: Callable[[str], Any] | None = None
) -> list[dict[str, Any]]:
    """The notices that hold now for `audit_reads_required` in force (`in_force(name)`;
    this process's value by default) other than "off": `fleet_not_ready` while the fleet
    is not known to be at its gate migration (`machines.fleet_at`), and the replica
    layout's notice. Nothing is read while it is "off"."""
    name = AUDIT_READS_REQUIRED_SETTING
    required = in_force(name) if in_force else settings.audit_reads_required
    if required == "off":
        return []
    ch = ch or get_client()
    notices = []
    if not await machines.fleet_at(ch, setting_gates.FLEET_GATED[name].migration()):
        text = FLEET_TEXT.format(setting=name, value=required)
        notices.append({"code": "fleet_not_ready", "setting": name, "text": text})
    return notices + await _receipt_layout(name, required, ch)


async def standing_within(timeout_s: float) -> list[dict[str, Any]]:
    """`standing` for this process's values, or the `advice_unavailable` notice when its
    reads raise or run past `timeout_s` while `audit_reads_required` is not "off": a
    value in force is never shown without a notice because the reads behind it failed.
    Either read may be the one that failed, so the notice names both the fleet's release
    and the replica layout as unknown."""
    try:
        async with asyncio.timeout(timeout_s):
            return await standing()
    except Exception as e:  # noqa: BLE001 — an unread notice says so, never fails the list
        log.info("settings: notices unread: %s", error_summary(e))
        required = settings.audit_reads_required
        if required == "off":
            return []
        return [_unread(AUDIT_READS_REQUIRED_SETTING, required, NOTICES_UNREAD_TEXT)]


async def _receipt_layout(name: str, value: Any, ch: _CHClient | None) -> list[dict[str, Any]]:
    """The notice of `audit_reads_required`=`value` on the replica layout read now."""
    try:
        shape = await replica_shape.read_shape(ch or get_client())
    except Exception as e:  # noqa: BLE001 — a notice that cannot be computed says so, never fails
        log.info("settings: replica layout unread: %s", error_summary(e))
        return [_unread(name, value)]
    if shape.kind != "two_replica_self_hosted":
        return []
    text = REPLICA_DOWN_TEXT.format(
        setting=name, value=value, active=shape.active, replicas=shape.replicas
    )
    return [{"code": "receipts_refused_while_replica_down", "setting": name, "text": text}]


def _unread(name: str, value: Any, template: str = SHAPE_UNREAD_TEXT) -> dict[str, Any]:
    """The notice of `name`=`value` when what `template` names was not read: the replica
    layout by default, so what one replica's loss means for it is not known."""
    text = template.format(setting=name, value=value)
    return {"code": "advice_unavailable", "setting": name, "text": text}


__all__ = ["advise", "standing", "standing_within"]
