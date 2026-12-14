"""`usage.month`: each org's metered month on this cell, and its share of each line of the
cell's bill (docs/operations/billing.md, "Cost per org").

One read of the month's meters (`server.insights.store.usage.month`). Under the Postgres
authority the store lines are metered by the hourly rollup and the daily gauges, and each
org's share of every line is its weight over all orgs' (`usage_cost.shares`), so what no
org's meter names is split in proportion and every line adds up to the bill a caller
gives. ClickHouse-only runs no rollup: the answer holds the request and spend meters.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime

from server.auth import authz
from server.auth.context import current_auth
from server.core import pg
from server.core.ch import get_client
from server.core.errors import AuthInsufficientError, ValidationError
from server.insights.api.models_usage import UsageMonthInput, UsageMonthOutput, UsageOrg
from server.insights.domain import usage_cost
from server.insights.store import usage
from server.observability import usage_meter
from server.operations.base import Role
from server.settings import settings

CH_ONLY_NOTE = (
    "store shares are not metered under ClickHouse-only: the answer holds the request and "
    "model spend meters"
)


def _admin() -> None:
    """Refuse anyone but a token that wields `platform_admin`, and every caller with auth
    off."""
    auth = current_auth()
    if (
        not settings.auth_actually_required()
        or auth is None
        or not auth.has_role(Role.PLATFORM_ADMIN)
    ):
        refused = "usage.month needs a token that wields platform_admin, on a server with auth on"
        raise AuthInsufficientError(
            authz.unwielded_note(refused, authz.wielding_admits(auth), auth)
        )


def _now() -> datetime:
    return datetime.now(UTC)


async def handle_usage_month(inp: UsageMonthInput) -> UsageMonthOutput:
    """Each org's metered month on this cell and its share of each line of the cell's
    bill: a platform admin's billing read."""
    _admin()
    try:
        first, after = usage_cost.month_bounds(inp.month)
    except ValueError:
        raise ValidationError(f"month {inp.month!r} is not a UTC month, YYYY-MM") from None
    named = sorted({o for o in inp.orgs if o not in ("", usage_cost.UNATTRIBUTED, "*")})
    rows = await usage.month(get_client(), first, after, named)
    whole: dict[str, int] = {}
    none: dict[str, int] = {}
    by_org: defaultdict[str, dict[str, int]] = defaultdict(dict)
    for org in named:
        by_org[org] = {}
    rolled: set[uuid.UUID] = set()
    for r in rows:
        org, meter, value = str(r["org"]), str(r["meter"]), int(r["value"])
        rolled.update(uuid.UUID(str(p)) for p in r["rolled"])
        if org == "":
            whole[meter] = value
        elif org == usage_cost.UNATTRIBUTED:
            none[meter] = value
        else:
            by_org[org][meter] = value
    metered = pg.enabled()
    law = usage_cost.Law(
        read_statement_us=settings.usage_cost_ch_read_statement_us,
        read_mib_us=settings.usage_cost_ch_read_mib_us,
        insert_us=settings.usage_cost_ch_insert_us,
    )
    orgs = []
    for org in sorted(by_org):
        meters = by_org[org]
        spend = meters.get(usage_meter.COST, 0) / 1e9
        shares = usage_cost.shares(meters, whole, none, law) if metered else {}
        dollars: dict[str, float] = {}
        if inp.bill is not None:
            dollars = {line: share * getattr(inp.bill, line) for line, share in shares.items()}
            dollars["model_spend"] = spend
            dollars["total"] = sum(dollars.values())
        orgs.append(
            UsageOrg(org=org, meters=meters, model_spend_usd=spend, shares=shares, dollars=dollars)
        )
    return UsageMonthOutput(
        month=inp.month,
        cell=settings.cell,
        store_shares=metered,
        note="" if metered else CH_ONLY_NOTE,
        unattributed_cpu_fraction=(
            usage_cost.unattributed_fraction(whole, none, law) if metered else 0.0
        ),
        partial_hours=(usage_cost.missing_hours(first, after, _now(), rolled) if metered else []),
        unproven=list(usage_cost.UNPROVEN) if metered else [],
        orgs=orgs,
    )
