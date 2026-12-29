"""Doctor's opt-in capacity reader, using its declared stores and operator route."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from server.cli import cell as cell_cli
from server.cli import doctor_cell
from server.cli._ch import connect_declared, disconnect, reads
from server.cli.doctor import FAIL, PASS, WARN, setting_in_force
from server.core import (
    capacity_class,
    cell,
    pg,
    pg_profile,
    runtime_overrides,
    settings_overrides,
)
from server.core.cell_identity import is_cell_name
from server.core.ch import CHClient, get_client
from server.core.numbers import percent
from server.core.vectors.index import thresholds
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.insights.store import ops as ops_store
from server.knowledge.api.models_vector_search import VectorSearchReportEntry
from server.memory.app import capacity
from server.settings import CAPACITY_CLASS_SETTING, settings

UNREAD_OVERRIDES = "unavailable: the stored overrides could not be read"


@dataclass(frozen=True)
class Deployment:
    """The deployment-wide readings `_observe` takes before the scope's."""

    # The capacity class in force ('' for none); None when the stored overrides that
    # declare it could not be read.
    declared: str | None
    # The deployment against its capacity class, or why it could not be judged.
    judged: capacity_class.Judgement | str
    # Each vector class's stored method thresholds with their source (`threshold_settings`);
    # None when the stored overrides could not be read.
    thresholds: str | None


def _placement() -> tuple[str, str, str]:
    """Use the existing operator read; no cell credential or quota mutation."""
    if not is_cell_name(settings.cell):
        return "capacity_placement", WARN, "unavailable: no configured cell"
    router = cell_cli.operator_router(argparse.Namespace(router=None))
    if isinstance(router, str):  # the operator router's own refusal, which says why
        return "capacity_placement", WARN, f"unavailable: {router}"
    try:
        row = cell_cli._read_row(router, settings.cell)
    except Exception:  # noqa: BLE001 — an unread directory is a warning, never a pass
        return "capacity_placement", WARN, "unavailable: directory read failed"
    if not isinstance(row, dict):  # the operator read's own refusal, which says why
        return "capacity_placement", WARN, f"unavailable: {row}"
    if row.get("cell") != settings.cell or row.get("deployment_id") != cell.deployment_id():
        return "capacity_placement", WARN, "unavailable: directory identity does not match"
    if "placements_max" not in row:
        return "capacity_placement", WARN, "missing quota: directory answer contains no limit"
    placed, maximum, closed = row.get("placed_orgs"), row["placements_max"], row.get("closed")
    if (
        type(placed) is not int
        or not 0 <= placed <= cell.PLACEMENTS_MAX
        or type(closed) is not bool
    ):
        return "capacity_placement", WARN, "unavailable: invalid directory limits"
    if maximum is not None and (
        type(maximum) is not int or not 0 <= maximum <= cell.PLACEMENTS_MAX
    ):
        return "capacity_placement", WARN, "unavailable: invalid directory quota"
    quota = "unlimited (no configured quota)" if maximum is None else str(maximum)
    return (
        "capacity_placement",
        PASS,
        (
            f"placed_orgs={placed}, placements_max={quota}, closed={closed}; "
            f"operator read completed at {datetime.now(UTC).isoformat()}"
        ),
    )


async def _open_verified(ch: CHClient, why: str) -> bool:
    """Connect `ch` to the declared stores for the read `why` names, refusing another
    deployment's, then compare them with the deployment before Postgres is read: doctor's
    authoritative deployment check, and on a cell its own row. False before the
    deployment's first boot, which recorded nothing to read; raises on stores of another
    deployment or cell."""
    await asyncio.wait_for(
        connect_declared(ch, org_free=reads(why), check_authority=True), timeout=10
    )
    if pg.enabled():
        before = await asyncio.wait_for(doctor_cell._deployment_check(ch), timeout=10)
        if before:  # before the first boot
            return False
    if settings.cell:
        async with asyncio.timeout(10):
            cell.set_deployment_id(await pg_profile.deployment_id())
            await cell.refresh()
        if cell.cli_gate_reason():
            raise ValueError("configured stores do not match the cell")
    return True


async def _deployment(ch: CHClient) -> Deployment:
    """The capacity class and the stored method thresholds, each as the server applies it,
    its override in this one read of the stored overrides first (`setting_in_force`), which
    also gives the thresholds' write times; nothing is adopted into this process. Each
    unread reading is its own line, never the scope's: with the overrides unread, the class
    is not judged from this process's environment."""
    try:
        stored, versions = await runtime_overrides.stored(ch=ch)
    except Exception:  # noqa: BLE001 — unread overrides are their own lines, not the scope's
        return Deployment(None, UNREAD_OVERRIDES, None)
    declared: str = setting_in_force(stored, CAPACITY_CLASS_SETTING)
    judged: capacity_class.Judgement | str
    try:
        judged = capacity_class.judge(declared, await ops_store.capacity_class_reading(ch=ch))
    except Exception:  # noqa: BLE001 — an unread class is its own line, not the scope's
        judged = "unavailable: the deployment's size could not be read"
    return Deployment(declared, judged, threshold_settings(stored, versions))


async def _observe(
    org: str | None, namespace: str | None
) -> tuple[Deployment | None, dict[str, object]]:
    from server.auth import tenancy

    ch = get_client()
    try:
        if not await _open_verified(ch, "loom doctor reads capacity"):
            return None, {
                "deployment": {"status": "unknown", "reason": "deployment has not booted"}
            }

        deployment = await _deployment(ch)

        async def authorized_scope() -> ReadFilters:
            assert org is not None  # observe calls this only with both names
            if not await tenancy.is_held(org):
                raise PermissionError("scope unavailable")
            return WHOLE_NAMESPACE

        observed = await capacity.observe(org, namespace, authorize=authorized_scope, ch=ch)
        return deployment, observed
    finally:
        first = sys.exception()
        try:
            await disconnect(ch)
        except BaseException:
            if first is None:
                raise


def capacity_checks(
    org: str | None, namespace: str | None, *, check: bool = False
) -> list[tuple[str, str, str]]:
    """One requested scope at most; failure is reported without raw database errors.
    With `check`, a deployment past 80% of its capacity class fails, and the vector
    method thresholds of `org` (every org's with None) are checked too: an org named
    without a namespace selects only those, beside the deployment's capacity."""
    if check and org is not None and namespace is None:
        if not capacity.org_valid(org):
            return [("capacity_scope", FAIL, "select one named org")]
        return _capacity(None, None, check=check) + vector_method_checks(org)
    if not capacity.selection_valid(org, namespace):
        return [("capacity_scope", FAIL, "select exactly one named org and namespace")]
    out = _capacity(org, namespace, check=check)
    return out + vector_method_checks(org) if check else out


def class_line(d: Deployment, *, check: bool = False) -> tuple[str, str, str]:
    """The deployment against its capacity class: WARN past 80% of the class's bound, FAIL
    with `check`; no class admitted is the default state, and passes. A class that could
    not be judged, `d.judged` saying why, is a WARN, and with `check` a FAIL while a class
    is declared or the overrides that declare one went unread (`declared` None): the gate
    fails closed on what it could not read, as `vector_method_checks` does."""
    j = d.judged
    if isinstance(j, str):
        return "capacity_class", FAIL if check and d.declared != "" else WARN, j
    text = capacity_class.detail(j)
    if not capacity_class.warns(j):
        return "capacity_class", PASS, text
    return "capacity_class", FAIL if check else WARN, f"{text}; {capacity_class.warning(j)}"


def threshold_settings(
    stored: runtime_overrides.Snapshot, versions: runtime_overrides.Versions
) -> str:
    """Each vector class's scan and exact thresholds as the server applies them, their
    overrides in `stored` first (`setting_in_force`), with where each came from:
    `set <date>` for an override in force, from when it was written (`versions`), else the
    source the settings listing names (`default`, `env`, ...)."""
    overrides = stored.get(runtime_overrides.SETTING, {})
    written = runtime_overrides.written_at(runtime_overrides.SETTING, stored, versions)
    rows = settings_overrides.rows(prefix="vector_method_threshold_")
    sources = {r["name"]: r["source"] for r in rows}

    def one(name: str) -> str:
        value = setting_in_force(stored, name)
        # `setting_in_force` returns the started-with value for an override the server
        # ignores; a stored override is its checked value, so equality means it is in force.
        at = written.get((name,))
        source = f"set {at:%Y-%m-%d}" if at and value == overrides[(name,)] else sources[name]
        return f"{value:,} ({source})"

    return "; ".join(
        f"{cls} scan {one(thresholds.setting(cls))}, exact {one(thresholds.exact_setting(cls))}"
        for cls in VECTOR_CLASSES
    )


async def _vector_report(
    org: str | None,
) -> tuple[list[VectorSearchReportEntry], datetime | None, bool]:
    """The scopes the threshold watch lists, from the declared stores once they are the
    deployment's (`_open_verified`), and when it last completed a pass, with whether that
    could be read. Raises before the deployment's first boot: the check fails closed."""
    from server.knowledge.app import vector_search_report

    ch = get_client()
    try:
        if not await _open_verified(ch, "loom doctor reads vector method thresholds"):
            raise ValueError("deployment has not booted")
        entries = await vector_search_report.rows(org, None, ch=ch)
        at, read = await vector_search_report.last_pass()
        return entries, at, read
    finally:
        await disconnect(ch)


def _scopes(entries: list[VectorSearchReportEntry]) -> str:
    """Up to five scopes as `namespace/class/scope share`."""
    named = [f"{e.namespace}/{e.vector_class}/{e.scope} {percent(e.share)}%" for e in entries]
    more = f" and {len(named) - 5} more" if len(named) > 5 else ""
    return ", ".join(named[:5]) + more


def vector_method_checks(org: str | None) -> list[tuple[str, str, str]]:
    """FAIL when a vector scope is past its method's threshold, when the stores or the
    watch's passes cannot be read, or when the watch has not completed a pass lately; WARN
    when one is past its report share."""
    from server.knowledge.app.vector_search_report import STALE_AFTER, rank_key, stale

    name = "vector_method_thresholds"
    try:
        entries, at, read = asyncio.run(_vector_report(org))
    except Exception:  # noqa: BLE001 — unread or mismatched stores fail the check, never pass it
        return [(name, FAIL, "the stores or deployment could not be verified")]
    if not read:
        return [(name, FAIL, "the vector method watch could not be read")]
    if stale(at):
        minutes = int(STALE_AFTER.total_seconds() // 60)
        return [
            (name, FAIL, f"the vector method watch has not completed a pass in {minutes} minutes")
        ]
    entries.sort(key=rank_key)
    over = [e for e in entries if e.threshold_state == "over"]
    if over:
        return [(name, FAIL, f"past the method threshold: {_scopes(over)}")]
    near = [e for e in entries if e.threshold_state == "report"]
    if near:
        return [(name, WARN, f"past the report share: {_scopes(near)}")]
    return [(name, PASS, "no vector scope is past its report share")]


def _capacity(org: str | None, namespace: str | None, *, check: bool) -> list[tuple[str, str, str]]:
    """The capacity observations of the deployment, its capacity class and stored method
    thresholds, and the one scope selected. With `check`, a deployment reading that could
    not be taken fails (`class_line`): the stores, or the stored overrides."""
    unread = FAIL if check else WARN
    try:
        deployment, answer = asyncio.run(_observe(org, namespace))
    except Exception:  # noqa: BLE001 — unread or mismatched stores are not capacity evidence
        return [("capacity", unread, "unavailable: stores or deployment could not be verified")]
    out = [_placement()]
    if deployment is not None:
        out.append(class_line(deployment, check=check))
        thresholds = deployment.thresholds
        out.append(
            ("vector_method_threshold_settings", PASS, thresholds)
            if thresholds is not None
            else ("vector_method_threshold_settings", unread, UNREAD_OVERRIDES)
        )
    for name, value in answer.items():
        grade = WARN if isinstance(value, dict) and value.get("status") == "unknown" else PASS
        if name == "scope" and isinstance(value, dict):
            counts = (value.get("live_heads"), value.get("vector_physical_rows"))
            if any(
                isinstance(count, dict) and count.get("status") == "unknown" for count in counts
            ):
                grade = WARN
        out.append((f"capacity_{name}", grade, json.dumps(value, sort_keys=True)))
    return out
