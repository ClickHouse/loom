"""`knowledge.vector_search_report`: the vector scopes past their method's report share,
or whose graph is not helping their searches, as the threshold watch last judged them,
ranked by their share of the deployment's scan CPU.

Every entry is named by the address an admin sets the scope by: a mirror's slots, which
live under the mirror's own name, are reported under the namespace that owns it, with
scope `mirror`, and a mirror the registry has written deleted is left out. So the
restricted filter, the ranking, the cursor and the incidents never read a mirror's name.

A scope whose slots are `EXPIRED_S` old reads as never evaluated: the watch rewrites the
slots of every scope it judges each `REWRITE_S`, so it no longer judges this one (its
rows are gone, or its org takes no work).
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple

from pydantic import BaseModel, create_model

from server.auth import authz
from server.auth.context import current_auth, restricted_hidden
from server.core import naming
from server.core.ch import set_query_tag
from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError
from server.core.repo_base import _CHClient
from server.core.vectors.index.classes import VectorClass
from server.knowledge.api.models_vector_search import (
    VectorSearchReportEntry,
    VectorSearchReportInput,
    VectorSearchReportOutput,
    VectorSearchStatusOutput,
)
from server.knowledge.domain import vector_method_report as report
from server.knowledge.store import mirrors
from server.knowledge.store import vector_method_watch as store
from server.observability import degradations
from server.settings import settings
from server.workers import status_store

log = logging.getLogger(__name__)

OP: Final = "knowledge.vector_search_report"
WATCH: Final = "knowledge_vector_method_watch"
# Three of the watch's intervals: a watch with no pass since reads as stale.
STALE_AFTER: Final = timedelta(seconds=900)
EVERY_ORG_REFUSED: Final = "Every organization needs the PLATFORM_ADMIN role; name an org."
# The entry fields a slot's detail holds as they are.
_ENTRY_DETAIL: Final = (
    "vector_class",
    "scope",
    "scope_kind",
    "configured",
    "serving",
    "share",
    "binding",
    "scan_cpu_share",
    "scope_vectors",
    "projected_p95_ms",
    "cpu_ms_per_search",
    "filtered_share",
    "rate_source",
    "cost",
    "evaluated_at",
)
_STATUS_DETAIL: Final = (
    "share",
    "binding",
    "scope_vectors",
    "projected_p95_ms",
    "cpu_ms_per_search",
    "filtered_share",
    "scan_cpu_share",
    "rate_source",
    "evaluated_at",
)
# The status's threshold fields alone, to read a detail by before the status holds it.
_STATUS_FIELDS: Final[dict[str, Any]] = {
    name: (field.annotation, field)
    for name, field in VectorSearchStatusOutput.model_fields.items()
    if name in {*_STATUS_DETAIL, "evaluated_method", "threshold_state", "flags", "recommended"}
}
_Status: Final[type[BaseModel]] = create_model("_Status", **_STATUS_FIELDS)


class _Held(NamedTuple):
    """What one scope's two slots say."""

    state: str
    not_helping: bool
    flags: list[str]
    detail: dict[str, Any]


def _held(held: Mapping[str, store.SlotRow], now: datetime) -> _Held | None:
    """Both slots carry the pass's detail; the newer row's is read. None once it is
    `EXPIRED_S` old."""
    newest = max(held.values(), key=lambda r: r.written_at)
    if (now - newest.written_at).total_seconds() >= report.EXPIRED_S:
        return None
    state = held[store.THRESHOLD].value if store.THRESHOLD in held else "clear"
    not_helping = store.NOT_HELPING in held and held[store.NOT_HELPING].value == "open"
    flags = (["method_threshold_passed"] if state != "clear" else []) + (
        ["method_not_helping"] if not_helping else []
    )
    return _Held(state, not_helping, flags, newest.detail)


def _entry(
    org: str,
    namespace: str,
    slots: Mapping[str, store.SlotRow],
    labels: Mapping[tuple[str, str], str],
    now: datetime,
) -> VectorSearchReportEntry | None:
    """The entry of one scope's slots; None while both read clear or have expired, or
    for a detail this release cannot read."""
    h = _held(slots, now)
    if h is None or (h.state == "clear" and not h.not_helping):
        return None
    d = h.detail
    label = labels.get((org, namespace), "") if d.get("vector_class") == "code" else ""
    try:
        return VectorSearchReportEntry.model_validate(
            {k: d.get(k) for k in _ENTRY_DETAIL}
            | {
                "org": org,
                "namespace": namespace,
                "label": label,
                "threshold_state": h.state,
                "not_helping": h.not_helping,
                "flags": h.flags,
                "recommended": d.get("recommended") or [],
            }
        )
    except (TypeError, ValueError) as e:
        log.warning("vector search report: a slot detail is unreadable: %s", error_summary(e))
        return None


def status_fields(slots: Mapping[str, store.SlotRow]) -> dict[str, Any]:
    """The status's threshold fields of one scope's slots; none before the watch
    evaluated it, once its slots expired, or for a detail this release cannot read."""
    h = _held(slots, utc_now()) if slots else None
    if h is None:
        return {}
    fields = {k: h.detail.get(k) for k in _STATUS_DETAIL}
    fields["evaluated_method"] = h.detail.get("serving")
    try:
        return _Status.model_validate(
            fields
            | {
                "threshold_state": h.state,
                "flags": h.flags,
                "recommended": h.detail.get("recommended") or [],
            }
        ).model_dump()
    except ValueError as e:
        log.warning("vector search status: a slot detail is unreadable: %s", error_summary(e))
        return {}


async def _labels(orgs: set[str]) -> dict[tuple[str, str], str]:
    """`repository@branch` of each code branch namespace of `orgs`."""
    if not orgs:
        return {}
    from server.code.app.index import repo_registry

    return {
        (r.org, r.namespace): f"{r.repo}@{r.git_branch}"
        for r in await repo_registry.refresh_db_repos()
        if r.org in orgs
    }


async def rows(
    org: str | None, cls: VectorClass | None, *, ch: _CHClient | None = None
) -> list[VectorSearchReportEntry]:
    """Every scope of `org` (every org's with None) the watch lists, of `cls` (every
    class with None), at its control's address, unranked."""
    found = await store.report_slots(org, ch=ch)
    scopes: dict[tuple[str, str, str], dict[str, store.SlotRow]] = defaultdict(dict)
    for r in found:
        kind, _, rest = r.slot.partition("/")
        if kind in (store.THRESHOLD, store.NOT_HELPING):
            scopes[r.org, r.namespace, rest][kind] = r
    keys = sorted({(o, ns) for o, ns, _ in scopes if naming.is_mirror_name(ns)})
    owners = await mirrors.owners_of(keys, live_only=True, ch=ch)
    labels = await _labels({o for o, _, rest in scopes if rest.startswith("code/")})
    now = utc_now()
    out: list[VectorSearchReportEntry] = []
    for (o, ns, _), held in scopes.items():
        namespace = owners.get((o, ns)) if naming.is_mirror_name(ns) else naming.target_of(ns)
        if namespace is None:
            continue
        entry = _entry(o, namespace, held, labels, now)
        if entry is not None and (cls is None or entry.vector_class == cls):
            out.append(entry)
    return out


RankKey = tuple[float, float, str, str, str, str]


def rank_key(e: VectorSearchReportEntry) -> RankKey:
    """Scan CPU share, then share, highest first, then the address."""
    return (-e.scan_cpu_share, -e.share, e.org, e.namespace, e.vector_class, e.scope)


def _after(cursor: str, scope: list[str]) -> RankKey:
    """The rank key of the last entry of the page before, from its cursor."""
    raw = decode_bound_key(cursor, scope)
    try:
        cpu, share, org, namespace, cls, at = json.loads(raw)
        if not all(isinstance(n, int | float) for n in (cpu, share)):
            raise ValueError(raw)
        return float(cpu), float(share), str(org), str(namespace), str(cls), str(at)
    except (TypeError, ValueError):
        raise not_issued() from None


async def last_pass() -> tuple[datetime | None, bool]:
    """When the watch last completed a pass, and whether that could be read: an unread
    status store is named in `degraded` as `watch_unread`."""
    try:
        at, _ = await status_store.newest_pass(WATCH, within=timedelta(days=1), counted="scopes")
    except Exception as e:  # noqa: BLE001 — an unread status store is named, never fails the report
        log.warning("vector search report: the watch's passes unread: %s", error_summary(e))
        degradations.partial("knowledge", "watch_unread")
        return None, False
    return at, True


def stale(at: datetime | None) -> bool:
    """Whether the watch has not completed a pass within `STALE_AFTER`."""
    return at is None or utc_now() - at > STALE_AFTER


async def handle_vector_search_report(
    input: VectorSearchReportInput,
) -> VectorSearchReportOutput:
    set_query_tag(OP)
    auth = current_auth()
    platform = authz.is_platform_admin(auth)
    if input.org is None and not platform:
        raise AuthInsufficientError(EVERY_ORG_REFUSED)
    at, read = await last_pass()
    if read and stale(at):
        degradations.partial("knowledge", "watch_stale")
    answer: dict[str, Any] = {
        "last_pass_at": at,
        "report_share": settings.vector_method_report_share,
    }
    hidden: set[str] = set()
    if input.org is not None and not platform:
        found, unverified = await restricted_hidden(input.org)
        if found == ["*"] or unverified:
            degradations.partial("knowledge", "restricted_unread")
            return VectorSearchReportOutput(**answer)
        hidden = set(found)
    listed = sorted(
        (e for e in await rows(input.org, input.vector_class) if e.namespace not in hidden),
        key=rank_key,
    )
    subject = auth.subject if auth is not None else "-"
    scope = [OP, input.org or "*", subject, input.vector_class or "*"]
    if input.cursor:
        after = _after(input.cursor, scope)
        listed = [e for e in listed if rank_key(e) > after]
    page = listed[: input.page_size]
    next_cursor = None
    if len(listed) > input.page_size:
        next_cursor = encode_bound_key(scope, json.dumps(list(rank_key(page[-1]))))
    return VectorSearchReportOutput(**answer, entries=page, next_cursor=next_cursor)
