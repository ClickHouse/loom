"""`knowledge.vector_search_report`: the vector scopes past their method's report share,
or whose graph is not helping their searches, as the threshold watch last judged them,
ranked by their share of the deployment's scan CPU.

Every entry is named by the address an admin sets the scope by: a mirror's slots, which
live under the mirror's own name, are reported under the namespace that owns it, with
scope `mirror`, and a mirror the registry has written deleted is left out. An owner's
mirrors share that address, so they are one entry, the most pressing of theirs. So the
restricted filter, the ranking, the cursor and the incidents never read a mirror's name.

A scope whose slots are `EXPIRED_S` old reads as never evaluated: the watch rewrites the
slots of every scope it keeps (`Judgement.kept`) each `REWRITE_S`, so it no longer judges
this one (its rows are gone, or its org takes no work), or has found nothing to report of
it since.

What the watch advises is an admin's to read: the methods recommended, why none are (a
graph the deployment refuses, or a set of the scope's still to serve, among them) and
the scope's share of the deployment's scan CPU. The report and its incidents
(`advice_text`) answer an org admin alone, as only it reads an org whole (`ops.incidents`'
`org_whole_read`), and a scope's status carries them for an admin of its namespace
(`scope_threshold`). A platform admin reads every org's report on
`/v1/admin/vector_search.report` (`server.insights.app.admin_routes`), less the orgs that
refuse it and each namespace it cannot read. Both leave out, beside the restricted
namespaces hidden from the caller, the repositories its reach does not cover and the
namespaces whose default label it does not hold.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple

from server.auth import namespace_labels
from server.auth.context import current_auth, repositories_hidden, restricted_hidden
from server.auth.jwt import AuthInfo
from server.code.app.index import repo_registry
from server.core import naming
from server.core.ch import set_query_tag
from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.principals import subject_in
from server.core.repo_base import _CHClient
from server.core.vectors.index import thresholds
from server.core.vectors.index.classes import VectorClass
from server.knowledge.api.models_vector_search import (
    ScopeThreshold,
    VectorSearchReportEntry,
    VectorSearchReportInput,
    VectorSearchReportOutput,
)
from server.knowledge.domain import vector_method_report as report
from server.knowledge.domain.vector_search_option import report_detail
from server.knowledge.store import mirrors
from server.knowledge.store import vector_method_watch as store
from server.observability import degradations
from server.settings import settings
from server.workers import status_store

log = logging.getLogger(__name__)

OP: Final = "knowledge.vector_search_report"
WATCH: Final = "knowledge_vector_method_watch"
STALE_AFTER: Final = timedelta(seconds=thresholds.FRESH_S)
EVERY_ORG_REFUSED: Final = (
    "every org's report is a platform admin's read on /v1/admin/vector_search.report; name an org"
)
# The entry fields a slot's detail holds as they are.
_ENTRY_DETAIL: Final = (
    "vector_class",
    "scope",
    "scope_kind",
    "configured",
    "serving",
    "pending_build",
    "graph_refused",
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
# The threshold fields of a scope's status a slot's detail holds as they are.
_STATUS_DETAIL: Final = (
    "pending_build",
    "graph_refused",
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
# How far past its threshold each state is, for `_urgency`.
_URGENCY: Final[Mapping[str, int]] = {"clear": 0, "report": 1, "over": 2}


class _Held(NamedTuple):
    """What one scope's two slots say."""

    state: str
    not_helping: bool
    flags: list[report.Flag]
    detail: dict[str, Any]


def _held(held: Mapping[str, store.SlotRow], now: datetime) -> _Held | None:
    """Both slots carry the pass's detail; the newer row's is read. None once it is
    `EXPIRED_S` old."""
    newest = max(held.values(), key=lambda r: r.written_at)
    if (now - newest.written_at).total_seconds() >= report.EXPIRED_S:
        return None
    state = held[store.THRESHOLD].value if store.THRESHOLD in held else "clear"
    not_helping = store.NOT_HELPING in held and held[store.NOT_HELPING].value == report.OPEN
    return _Held(state, not_helping, report.flags(state, not_helping), newest.detail)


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


def scope_threshold(slots: Mapping[str, store.SlotRow]) -> ScopeThreshold | None:
    """What one scope's slots say for its status; None while they say nothing to act on
    (clear, its graph helping, not rarely served), before the watch evaluated it, once its
    slots expired, or for a detail this release cannot read."""
    h = _held(slots, utc_now()) if slots else None
    if h is None or (
        h.state == "clear" and not h.not_helping and h.detail.get("rarely_served") is not True
    ):
        return None
    try:
        return ScopeThreshold.model_validate(
            {k: h.detail.get(k) for k in _STATUS_DETAIL}
            | {
                "threshold_state": h.state,
                "evaluated_method": h.detail.get("serving"),
                "flags": h.flags,
                "recommended": h.detail.get("recommended") or [],
            }
        )
    except ValueError as e:
        log.warning("vector search status: a slot detail is unreadable: %s", error_summary(e))
        return None


def _urgency(t: ScopeThreshold | VectorSearchReportEntry) -> tuple[int, bool, float]:
    """How far past its threshold a finding is: `over`, then `report`, then not helping,
    then the larger share."""
    return _URGENCY[t.threshold_state], "method_not_helping" in t.flags, t.share


def advice_text(e: VectorSearchReportEntry) -> str:
    """One entry as a line in method ids: its binding text, then the methods recommended
    or the sentence that says why there are none."""
    return report_detail(
        e.binding,
        e.share,
        e.serving,
        e.filtered_share,
        recommended=e.recommended,
        scope=e.scope,
        pending_build=e.pending_build,
        graph_refused=e.graph_refused,
    )


async def _labels(orgs: set[str]) -> dict[tuple[str, str], str]:
    """`repository@branch` of each code branch namespace of `orgs`."""
    if not orgs:
        return {}
    return {
        (r.org, r.namespace): f"{r.repo}@{r.git_branch}"
        for r in await repo_registry.refresh_db_repos()
        if r.org in orgs
    }


async def rows(
    org: str | None, cls: VectorClass | None, *, ch: _CHClient | None = None
) -> list[VectorSearchReportEntry]:
    """Every scope of `org` (every org's with None) the watch lists, of `cls` (every
    class with None), at its control's address, unranked; of an owner's mirrors, the
    most pressing (`_urgency`), then the one taking the most scan CPU."""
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
    out: dict[tuple[str, str, str, str], VectorSearchReportEntry] = {}
    for (o, ns, _), held in scopes.items():
        namespace = owners.get((o, ns)) if naming.is_mirror_name(ns) else naming.target_of(ns)
        if namespace is None:
            continue
        entry = _entry(o, namespace, held, labels, now)
        if entry is None or (cls is not None and entry.vector_class != cls):
            continue
        at = (o, namespace, entry.vector_class, entry.scope)
        kept = out.get(at)
        if kept is None or _folded(entry) > _folded(kept):
            out[at] = entry
    return list(out.values())


def _folded(e: VectorSearchReportEntry) -> tuple[tuple[int, bool, float], float]:
    """Which of the entries at one address (an owner's mirrors) is reported."""
    return _urgency(e), e.scan_cpu_share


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
    """When the watch last completed a pass of those the status store keeps, whatever its
    age, so a stale watch names when it last ran; and whether that could be read: an
    unread status store is named in `degraded` as `watch_unread`."""
    try:
        at, _ = await status_store.newest_pass(WATCH, within=status_store.KEPT, counted="scopes")
    except Exception as e:  # noqa: BLE001 — an unread status store is named, never fails the report
        log.warning("vector search report: the watch's passes unread: %s", error_summary(e))
        degradations.partial("knowledge", "watch_unread")
        return None, False
    return at, True


def stale(at: datetime | None) -> bool:
    """Whether the watch has not completed a pass within `STALE_AFTER`."""
    return at is None or utc_now() - at > STALE_AFTER


async def watch_summary() -> dict[str, Any]:
    """The fields every answer of the report carries: when the watch last completed a pass,
    a stale watch noted in `degraded`, and the share past which a scope is listed."""
    at, read = await last_pass()
    if read and stale(at):
        degradations.partial("knowledge", "watch_stale")
    return {"last_pass_at": at, "report_share": settings.vector_method_report_share}


def paged(
    input: VectorSearchReportInput,
    listed: list[VectorSearchReportEntry],
    summary: dict[str, Any],
    caller: AuthInfo | None,
) -> VectorSearchReportOutput:
    """The page `input` asks for of `listed`, the entries the caller is shown, ranked by
    `rank_key`; its cursor is bound to the org `input` names, the caller as it is there
    (`subject_in`, so an operator's cursor never reads back for a member who shares its
    handle, nor the member's for it) and the class."""
    listed = sorted(listed, key=rank_key)
    org = input.org or "*"
    subject = subject_in(caller, org) if caller is not None else "-"
    scope = [OP, org, subject, input.vector_class or "*"]
    if input.cursor:
        after = _after(input.cursor, scope)
        listed = [e for e in listed if rank_key(e) > after]
    page = listed[: input.page_size]
    next_cursor = None
    if len(listed) > input.page_size:
        next_cursor = encode_bound_key(scope, json.dumps(list(rank_key(page[-1]))))
    return VectorSearchReportOutput(**summary, entries=page, next_cursor=next_cursor)


async def handle_vector_search_report(
    input: VectorSearchReportInput,
) -> VectorSearchReportOutput:
    """One org's report, for an org admin of it, less each namespace an org-wide read by
    the caller leaves out: a restricted one hidden from it, and those `_hidden_unrestricted`
    names. Every org's is a platform admin's read on `/v1/admin/vector_search.report`: the
    op refuses a call that names no org. A restricted set or a grant that cannot be read
    answers no entry, noted `knowledge: restricted_unread`."""
    set_query_tag(OP)
    if input.org is None:
        raise AuthInsufficientError(EVERY_ORG_REFUSED)
    summary = await watch_summary()
    found, unverified = await restricted_hidden(input.org)
    if found == ["*"] or unverified:
        degradations.partial("knowledge", "restricted_unread")
        return VectorSearchReportOutput(**summary)
    hidden = {*found, *await _hidden_unrestricted(input.org)}
    listed = [e for e in await rows(input.org, input.vector_class) if e.namespace not in hidden]
    return paged(input, listed, summary, current_auth())


async def _hidden_unrestricted(org: str) -> list[str]:
    """The namespaces of `org` the report leaves out beside the restricted ones: each
    repository the caller's reach does not cover (`repositories_hidden`), as an org admin's
    reach covers none, and each namespace whose default label the caller does not hold
    (`namespace_labels.hidden_names`), which the gate answers as missing. Empty with auth
    off. Raises BackendUnavailableError (503) when the repository registry cannot be read
    and `LabelStateUnavailable` (503) when the label state cannot."""
    auth = current_auth()
    if auth is None:
        return []
    repositories = await repositories_hidden(auth, org)
    if repositories == ["*"]:
        raise BackendUnavailableError("the repositories of the org cannot be read yet")
    return [*repositories, *await namespace_labels.hidden_names(auth, org)]
