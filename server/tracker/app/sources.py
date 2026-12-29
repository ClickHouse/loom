"""tracker.source.* — the tracker sources an org has, read for the dashboard and the
CLI.

`tracker.source.list` is org-level (no namespace to gate on): any signed-in
principal of an org sees every tracker source the org has, its contract verdict,
its breaker, and the tracker namespaces reading it — each with the directory
row's effective join rule and the caller's own standing there, so a card can
offer Join / Request / Open without another call. Secrets are never on the
wire: a source is named by host and database, never by user or password.

A source is named on the wire by the name its org knows it by, and keyed inside by
its deployment-unique key (`sources.key_for`). Another org's source answers as an
unknown name does, so an answer never confirms that a name exists elsewhere.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from server.auth import authz
from server.auth.context import current_auth, current_caller
from server.auth.grant_claims import accounts_change, source_change, to_its_end_within_claims
from server.auth.single_user import acting_subject
from server.core import governance_journal, naming, pg, pg_registry
from server.core.datetimes import utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GrantBusyError,
    LegalHoldError,
    ValidationError,
    caller_text,
)
from server.core.grant_sql import UNENDED_GRANT
from server.core.listed_names import quoted_name
from server.core.logging_config import request_id_var
from server.core.principals import subject_in
from server.core.secrets_at_rest import SealingUnavailable, root_names
from server.identity.api.models import NamespaceDeleteInput
from server.identity.app import namespace as namespace_ops
from server.observability import audit, degradations
from server.observability.metrics import record_tracker_edges_dropped
from server.operations.base import Role, rank_role
from server.settings import settings
from server.tracker.api.models import (
    AudienceCheck,
    CurrentRuleView,
    DanglingEdges,
    StoreHealth,
    TemplateReadiness,
    TrackerContractInput,
    TrackerContractOutput,
    TrackerSourceAddInput,
    TrackerSourceAddOutput,
    TrackerSourceCheckInput,
    TrackerSourceCheckOutput,
    TrackerSourceInspectInput,
    TrackerSourceInspectOutput,
    TrackerSourceListInput,
    TrackerSourceListOutput,
    TrackerSourceRemoveInput,
    TrackerSourceRemoveOutput,
    TrackerSourceRotateInput,
    TrackerSourceRotateOutput,
    TrackerSourceSetAudienceInput,
    TrackerSourceSetAudienceOutput,
    TrackerSourceSetMappingInput,
    TrackerSourceSetMappingOutput,
)
from server.tracker.app import contract
from server.tracker.domain import catalogue, feature_sample, store_loom
from server.tracker.domain import contract as record_contract
from server.tracker.domain.current import CURRENT, VERSION_RULE, rule_text
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.scope import (
    RESTRICTED_ONLY,
    Audience,
    Reach,
    reach,
    restricted_repo,
    settings_held,
)
from server.tracker.domain.sources import (
    DATABASE_SPELLING,
    SOURCE_NAME_RE,
    DbSource,
    NamespaceEntry,
)
from server.tracker.store.source import contract_reports, source_health

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.grant_cache import GrantMap

logger = logging.getLogger(__name__)


def _require_same_org(org: str) -> None:
    from server.auth.authz import may_act_in_org
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        raise AuthInsufficientError(f"principal cannot act in org {quoted_name(org)}")


def _key(org: str, name: str) -> str:
    """The key of the source `org` knows as `name`; an unknown name, and another org's
    source of the name, are refused alike."""
    from server.tracker.domain import sources

    key = sources.key_for(org, name)
    if key is None:
        raise ValidationError(f"{name!r} is not a registered tracker source", code="NOT_A_SOURCE")
    return key


def _contract_shown(report: record_contract.ContractReport, name: str) -> dict[str, Any]:
    """A report as an answer shows it: under the source's name, never its key."""
    return {**report.to_dict(), "source": name}


# The directory columns a tracker namespace's listing reads.
_DIRECTORY_COLUMNS = (
    "namespace",
    "visibility",
    "join_policy",
    "requires_approval",
    "classification",
    "kind",
    "active",
)


async def _directory_rows(org: str, names: list[str]) -> dict[str, dict[str, Any]]:
    """The loom.namespaces rows of the tracker namespaces, by name (under the Postgres
    authority, the registry head's)."""
    if not names:
        return {}
    from server.core.ch import get_client

    if pg.enabled():
        rows = await pg_registry.select(
            _DIRECTORY_COLUMNS, "org = $1 AND namespace = ANY($2::text[])", org, names
        )
    else:
        rows = await get_client().query_all(
            """
            SELECT namespace, toString(visibility) AS visibility,
                   toString(join_policy) AS join_policy,
                   requires_approval, toString(classification) AS classification,
                   toString(kind) AS kind, active
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace IN {names:Array(String)}
            """,
            params={"org": org, "names": names},
        )
    return {str(r.get("namespace") or ""): dict(r) for r in rows}


async def _caller_grants(org: str, subject: str, names: list[str]) -> dict[str, dict[str, str]]:
    """The caller's live grant per tracker namespace: {namespace: {role, pending_role}}."""
    if not subject or not names:
        return {}
    from server.auth.aliases import grant_spellings, subject_aliases
    from server.core.ch import get_client

    subs = grant_spellings(subject, await subject_aliases(org, subject))
    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT namespace, role, status, coalesce(pending_role, '') AS pending_role"
            " FROM loom.namespace_grants WHERE org = $1 AND subject = ANY($2)"
            f" AND namespace = ANY($3) AND {UNENDED_GRANT}",
            org,
            subs,
            names,
        )
    else:
        rows = await get_client().query_all(
            """
        SELECT namespace, toString(role) AS role, toString(status) AS status,
               toString(ifNull(pending_role, '')) AS pending_role
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND subject IN {subs:Array(String)}
          AND namespace IN {names:Array(String)} AND {unended}
        """.replace("{unended}", UNENDED_GRANT),
            params={"org": org, "sub": subject, "subs": subs, "names": names},
        )
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        ns = str(r.get("namespace") or "")
        status = str(r.get("status") or "active")
        role = str(r.get("role") or "")
        pending = str(r.get("pending_role") or "")
        if status == "pending":
            out[ns] = {"role": "", "pending_role": pending or role}
        else:
            out[ns] = {"role": role, "pending_role": pending}
    return out


async def _creator_grants(org: str) -> GrantMap | None:
    """The live grants of the creator the caller reads through: a delegated token's
    `creator`, whose grant its gate checks (`authz._check_delegated`), else an inheriting
    service account's (`service_accounts.inheriting_creator`); None for any other caller or
    a failed read, which reads as no inheritance, as the gate's own does."""
    from server.auth.service_accounts import inheriting_creator
    from server.core import grant_cache

    auth = current_auth()
    if auth is None:
        return None
    try:
        creator = auth.creator or await inheriting_creator(org, acting_subject(org))
        return await grant_cache.grant_map(org, creator) if creator else None
    except Exception as e:  # noqa: BLE001 — the listing must not fail on the creator's grants
        degradations.partial("tracker", "inherited_roles_unread", e)
        return None


CONTRACT_SNAPSHOT_KEY = "qa_contract_snapshot"  # storage key
FRESHNESS_SNAPSHOT_KEY = "qa_freshness_snapshot"
FEED_STATE_KEY = "feed"  # storage key
# How a failed feed run ended. The row and the wire carry one of these, never an
# exception's text: a refusal can name a key file, a host or a repository.
FEED_ERROR_CODES: tuple[str, ...] = (
    "credential",
    "provider",
    "capacity",
    "refused",
    "timeout",
    "internal",
)


async def _published(
    org: str, ns: str, key: str, max_age_s: float | None = None
) -> dict[str, Any] | None:
    """A view another process published within
    `max_age_s`, from `code_index_state`; None for none, stale or unparsable."""
    if max_age_s is None:
        max_age_s = settings.tracker_snapshot_ttl_s
    import json
    from datetime import UTC, datetime

    from server.code.app.reads import code_index

    try:
        rows = await code_index().all_state(org, ns)
    except Exception as e:  # noqa: BLE001 — reads live instead
        logger.debug("tracker.source.list: published read failed: %s", e)
        return None
    row = rows.get(key) if isinstance(rows, dict) else None
    if not isinstance(row, dict) or not row.get("value"):
        return None
    at = row.get("updated_at")
    if not isinstance(at, datetime):
        return None
    at_utc = at if at.tzinfo else at.replace(tzinfo=UTC)
    if (datetime.now(UTC) - at_utc).total_seconds() > max_age_s:
        return None
    try:
        out = json.loads(str(row["value"]))
    except Exception:  # noqa: BLE001 — reads live instead
        return None
    return out if isinstance(out, dict) else None


async def _publish(org: str, ns: str, key: str, view: dict[str, Any]) -> None:
    import json

    from server.code.app.reads import code_index

    try:
        await code_index().set_state(
            org,
            ns,
            key,
            json.dumps(view, default=str),
            detail="tracker view shared across processes",
        )
    except Exception as e:  # noqa: BLE001 — a failed publish costs nothing but the next miss
        logger.debug("tracker.source.list: publish failed: %s", e)


def _source_ns(name: str) -> str:
    """The `code_index_state` namespace a source's org-level rows live under."""
    return f"tracker-source:{name}"


async def record_feed_run(org: str, name: str, *, provider: str, ok: bool, error: str = "") -> None:
    """Store how the source's last feed run ended: one row per source, replaced by the
    next run of any of its repositories. `error` is "" for a run that ended without one,
    else a code of `FEED_ERROR_CODES`. A failed write raises: the caller decides what an
    unreported run means."""
    import json

    from server.code.app.reads import code_index

    # The check keeps an exception's text out of the row whatever a caller passes.
    if error not in (("",) if ok else FEED_ERROR_CODES):
        raise ValueError("unknown feed error code")
    value = {
        "provider": provider,
        "last_run_at": utc_now().replace(microsecond=0).isoformat(),
        "ok": ok,
        "error": error,
    }
    await code_index().set_state(
        org,
        _source_ns(name),
        FEED_STATE_KEY,
        json.dumps(value),
        detail="the last tracker feed run",
    )


def _feed_view(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The stored feed report as a row serves it: its four keys, typed, and nothing else
    of the stored value. None when no run was reported: no row, an emptied one, or a
    value that is not a JSON object."""
    import json

    raw = str((entry or {}).get("value") or "")
    if not raw:
        return None
    try:
        stored = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(stored, dict):
        return None
    return {
        "provider": str(stored.get("provider") or ""),
        "last_run_at": str(stored.get("last_run_at") or ""),
        "ok": stored.get("ok") is True,
        "error": str(stored.get("error") or ""),
    }


async def _feed_views(org: str, names: list[str]) -> dict[str, dict[str, Any] | None] | None:
    """Each source's feed report, in one state read for the whole listing. None when the
    read failed: the rows then carry no `feed`, which says not known, where a `feed` of
    None says no run was reported."""
    from server.code.app.reads import code_index

    try:
        states = await code_index().all_state_many([(org, _source_ns(n)) for n in names])
    except Exception as e:  # noqa: BLE001 — the listing must not fail on the feed report
        degradations.partial("tracker", "feed_unread", e)
        return None
    return {n: _feed_view(states.get((org, _source_ns(n)), {}).get(FEED_STATE_KEY)) for n in names}


async def _forget_feed(org: str, name: str) -> None:
    """Empty a retired source's feed report with a newer empty row, which reads as no
    run reported; a later source of the same name starts without it."""
    from server.code.app.reads import code_index

    try:
        await code_index().set_state(org, _source_ns(name), FEED_STATE_KEY, "")
    except Exception as e:  # noqa: BLE001 — the source is retired either way
        logger.warning("tracker.source.remove: feed report of %s/%s not cleared: %s", org, name, e)


# The summary of a source whose check has not answered yet. The dashboard reads any other
# summary of a view with no verdict as the reason nothing is read from the source
# (`CONTRACT_UNCHECKED` in frontend/src/lib/trackerSources.ts).
CONTRACT_UNCHECKED = "unchecked"


def _no_verdict(summary: str) -> dict[str, Any]:
    """The contract view of a source no check answered for, with why in `summary`."""
    return {
        "ok": None,
        "summary": summary,
        "checked_at": "",
        "optional_present": [],
        "features": {},
        "readiness": None,
    }


async def _read_again_past_an_unopened(keys: Iterable[str]) -> bool:
    """One forced read of the registry when this process's snapshot holds a source of
    `keys` whose stored password does not open, and whether it was made: a rotate or a
    reseal another process served may be newer than the snapshot, and the caller who has
    just rotated must not be told to rotate."""
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    if not any(sources.credential_unopened(key) for key in keys):
        return False
    await registry_sources.refresh_db_sources(force=True)
    return True


def _verdict_view(rep: record_contract.ContractReport) -> dict[str, Any]:
    """A contract report as a source card shows it, with its templates' readiness."""
    d = rep.to_dict()
    rows = template_readiness(rep)
    return {
        "ok": d["ok"],
        "summary": d["summary"],
        "checked_at": _iso(rep.checked_at),
        "optional_present": d["optional_present"],
        "features": d["features"],
        # the card's templates row: how many are ready, and each one not provided
        "readiness": {
            "ready": sum(r.status == "ready" for r in rows),
            "not_provided": [
                {"template": r.template, "missing": r.not_provided}
                for r in rows
                if r.status == "not_provided"
            ],
        },
    }


def _loom_contract_view(name: str, spec: store_loom.StoreSpec | None) -> dict[str, Any]:
    """A binding on Loom's store's verdict, from its stored spec alone: nothing is read,
    cached or published, so its card is never unchecked."""
    if spec is None:
        return {**_no_verdict(_SPEC_UNPARSED), "ok": False}
    return _verdict_view(store_loom.report_for(spec, name, checked_at=time.monotonic()))


_SPEC_UNPARSED = "store_spec does not parse"
# The audience check's note for a binding on Loom's store: its containers are read under
# each caller's own scope, so no admin's check samples them for every reader.
_LOOM_UNSAMPLED = "containers unchecked: a binding on Loom's store is not sampled"


async def _contract_view(
    key: str, name: str, database: str, configured: bool, org: str = ""
) -> dict[str, Any]:
    """The cached contract verdict of the source keyed `key`, which `org` knows as
    `name`, else one bounded check; never raises. A source whose stored password does not
    open is not read, whatever was cached while it did: the card says why."""
    from server.tracker.domain import sources

    if sources.credential_unopened(key):
        return _no_verdict("the stored password no longer opens; rotate the credential")
    rep = contract_reports.cached(key)
    if rep is None and configured and org:
        # A verdict another process reached within the minute — the check itself costs ~120 ms
        # of handler time, which a cold listing would otherwise pay on most dashboard calls.
        published = await _published(org, _source_ns(name), CONTRACT_SNAPSHOT_KEY)
        if published is not None:
            return published
    checked_here = False
    if rep is None and configured and contract.enforced():
        try:
            rep = await asyncio.wait_for(
                contract.check_shared(key, database),
                timeout=settings.tracker_contract_check_budget_s,
            )
            checked_here = rep is not None
        except Exception as e:  # noqa: BLE001 — the card says "unchecked", not a 500
            degradations.partial("tracker", "contract_unchecked", e)
            logger.info("tracker.source.list: contract check of %r did not answer: %s", key, e)
            rep = None
    if rep is None:
        return _no_verdict(CONTRACT_UNCHECKED)
    view = _verdict_view(rep)
    if checked_here and org:
        await _publish(org, _source_ns(name), CONTRACT_SNAPSHOT_KEY, view)
    return view


def template_readiness(rep: record_contract.ContractReport | None) -> list[TemplateReadiness]:
    """Each template's readiness on a source's report, with the setting inputs Loom's own
    configuration holds; `unchecked` without a report."""
    return [
        TemplateReadiness.model_validate(r)
        for r in catalogue.readiness(rep, settings_set=settings_held())
    ]


def _iso(monotonic_at: float) -> str:
    """A `time.monotonic()` stamp rendered as the wall-clock ISO instant it
    corresponds to ("" when never)."""
    import time
    from datetime import UTC, datetime

    if not monotonic_at:
        return ""
    wall = time.time() - (time.monotonic() - monotonic_at)
    return datetime.fromtimestamp(wall, UTC).replace(microsecond=0).isoformat()


def _breaker_view(key: str, configured: bool) -> dict[str, Any]:
    """The source's breaker; a source without a credential has nothing to
    break yet and says so."""
    from server.tracker.store.source import qa_intel

    if not configured:
        return {"state": "unconfigured", "consecutive_failures": 0}
    try:
        return dict(qa_intel.circuit_status(key))
    except Exception:  # noqa: BLE001 — no slot yet: nothing has failed
        return {"state": "CLOSED", "consecutive_failures": 0}


async def _freshness(org: str, namespace: str) -> dict[str, Any]:
    """Item counts and the newest update of the source, read through one
    standard namespace of it; {} when it cannot be read in time."""
    from server.tracker.app.source import tracker_source

    # The counts another process read within the
    # minute, before a bounded read of the source itself.
    published = await _published(org, namespace, FRESHNESS_SNAPSHOT_KEY)
    if published is not None:
        return published
    try:
        out = await asyncio.wait_for(
            tracker_source(org, namespace).item_counts(org, namespace),
            timeout=settings.tracker_freshness_budget_s,
        )
    except Exception as e:  # noqa: BLE001 — freshness is advisory
        degradations.partial("tracker", "freshness_unread", e)
        logger.info("tracker.source.list: freshness of %s/%s did not answer: %s", org, namespace, e)
        return {}
    if isinstance(out, dict) and out:
        await _publish(org, namespace, FRESHNESS_SNAPSHOT_KEY, out)
    return out


def _namespace_view(
    org: str,
    entry: Any,
    row: dict[str, Any] | None,
    grant: dict[str, str] | None,
    creator_grants: GrantMap | None,
) -> dict[str, Any]:
    from server.identity.domain.join_policy import effective_join_policy

    if row is not None:
        join_policy = effective_join_policy(row)
        classification = str(row.get("classification") or "standard")
        visibility = str(row.get("visibility") or "private")
        registered = bool(row.get("active", True))
    else:
        # the row is written at the leader's next boot; until
        # then the map says what it will be
        join_policy = "approval" if entry.restricted else "open"
        classification = "restricted" if entry.restricted else "standard"
        visibility = "private"
        registered = False
    held = _held(org, entry.namespace, classification, grant, creator_grants)
    return {
        "namespace": entry.namespace,
        "kind": "tracker",
        "visibility": visibility,
        "repos": list(entry.repos),
        "classification": classification,
        "join_policy": join_policy,
        "registered": registered,
        "member_role": (grant or {}).get("role", ""),
        "pending_role": (grant or {}).get("pending_role", ""),
        "held_role": held,
        "audience_declared": entry.audience is not None,
        # which rows it reads is admin data: an admin of the namespace sees it
        **(
            {"audience": entry.audience.model_dump()}
            if entry.audience is not None and held == "admin"
            else {}
        ),
    }


def _held(
    org: str,
    namespace: str,
    classification: str,
    grant: dict[str, str] | None,
    creator_grants: GrantMap | None,
) -> str:
    """`_namespace_view`'s `held_role`: the role the caller holds the namespace with. A
    delegated token's is the role its gate admits it at (`authz.delegated_role`): its
    creator's live grant within the token's own claim, and on a restricted namespace also at
    most the token's own grant and at most `writer`. Any other caller's is its own active
    grant, else, off a restricted namespace, an inheriting service account's creator's
    (`authz._lookup_grant`); a restricted namespace's gate also needs the token to name it.
    "" for none."""
    from server.identity.app.namespace_classification import is_restricted_cached

    own = (grant or {}).get("role", "")
    restricted = classification == "restricted" or is_restricted_cached(org, namespace)
    creator = None if creator_grants is None else rank_role(creator_grants.rank(namespace) or 0)
    auth = current_auth()
    if auth is not None and auth.creator:
        role = authz.delegated_role(
            auth,
            org,
            namespace,
            creator=creator,
            own=authz.grant_role(own),
            restricted=restricted,
        )
    elif own:
        return own
    else:
        role = None if restricted else creator
    return "" if role is None else role.name.lower()


async def handle_tracker_source_list(input: TrackerSourceListInput) -> TrackerSourceListOutput:
    from server.settings import settings
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(input.org)
    # The TTL refresh runs on every listing, so a tracker added on another process shows up
    # here without waiting for this process's next tracker read; `fresh` (the page right after
    # its own add) forces a consistent re-read
    await registry_sources.refresh_db_sources(force=bool(input.fresh))
    if not input.fresh:
        await _read_again_past_an_unopened(
            ep.key for ep in sources.endpoints_for(input.org).values()
        )
    subject = acting_subject(input.org)
    by_key = {ep.key: ep for ep in sources.endpoints_for(input.org).values()}
    entries = sources.namespace_entries_for(input.org)
    names = sorted(entries)
    # A namespace may name a source with no endpoint yet: it is listed by its key's name
    shown = {e.source: sources.key_name(e.source) for e in entries.values()} | {
        k: ep.name for k, ep in by_key.items()
    }
    if not shown:
        return TrackerSourceListOutput(
            sources=[], self_service=bool(settings.tracker_self_service_enabled)
        )
    keys = sorted(shown, key=lambda k: (shown[k], k))
    held = registry_sources.by_name()
    rows, grants, creator_grants, feeds = await asyncio.gather(
        _directory_rows(input.org, names),
        _caller_grants(input.org, subject, names),
        _creator_grants(input.org),
        _feed_views(input.org, sorted(set(shown.values()))),
    )
    out: list[dict[str, Any]] = []
    for key in keys:
        name, ep = shown[key], by_key.get(key)
        ns_views = [
            _namespace_view(input.org, e, rows.get(ns), grants.get(ns), creator_grants)
            for ns, e in sorted(entries.items())
            if e.source == key
        ]
        row = held.get((input.org, name)) if sources.is_registry_key(key) else None
        if ep is not None and ep.store == "loom":
            out.append(_loom_row(name, key, ep, ns_views, row))
            continue
        kept_spec = store_loom.parse_spec(row.store_spec_json) if row is not None else None
        configured = ep is not None and sources.credential_configured(key)
        fresh_ns = next((v["namespace"] for v in ns_views if v["classification"] == "standard"), "")
        contract_view, freshness = await asyncio.gather(
            _contract_view(key, name, ep.database if ep else "", configured, org=input.org),
            _freshness(input.org, fresh_ns)
            if (configured and fresh_ns and not sources.credential_unopened(key))
            else _none(),
        )
        out.append(
            {
                "name": name,
                "origin": sources.source_origin(key),
                "host": ep.host if ep else "",
                "port": ep.port if ep else 0,
                "database": ep.database if ep else "",
                "configured": configured,
                "contract": contract_view,
                "breaker": _breaker_view(key, configured),
                "freshness": freshness,
                "namespaces": ns_views,
                # How the tracker is read — its own tables through a
                # mapping (no secret in it: table and column names), or loom's views
                "mode": "mapping" if (ep is not None and ep.mapping_json) else "views",
                "mapping": _mapping_view(ep.mapping_json if ep is not None else ""),
                "store": "external",
                # the spec it keeps for switching back to Loom's store, to whom a loom
                # binding's is shown
                **(
                    {"store_spec": kept_spec.model_dump(mode="json")}
                    if kept_spec is not None and _admin_of_every(ns_views)
                    else {}
                ),
                # The last feed run (None: none was reported); left out when unread.
                **({} if feeds is None else {"feed": feeds.get(name)}),
            }
        )
    return TrackerSourceListOutput(
        sources=out, self_service=bool(settings.tracker_self_service_enabled)
    )


def _loom_row(
    name: str, key: str, ep: Any, ns_views: list[dict[str, Any]], row: DbSource | None
) -> dict[str, Any]:
    """A binding on Loom's store as the listing shows it, from its stored spec: configured
    when the spec parses, a breaker no external client can trip, no freshness (counts over
    Loom's store depend on the caller's reach, and the listing's are published to every
    caller) and no feed. Its spec is shown to an admin of every one of its namespaces. Its
    host and database are those of the external database its registry `row` keeps for
    switching back, empty for a binding added on Loom's store."""
    from server.tracker.domain import sources

    spec = store_loom.parse_spec(ep.store_spec_json)
    kept_database = row if row is not None and row.host else None
    return {
        "name": name,
        "origin": sources.source_origin(key),
        "host": kept_database.host if kept_database else "",
        "port": kept_database.port if kept_database else 0,
        "database": kept_database.database if kept_database else "",
        "configured": spec is not None,
        "contract": _loom_contract_view(name, spec),
        "breaker": {"state": "CLOSED", "consecutive_failures": 0},
        "freshness": {},
        "namespaces": ns_views,
        "mode": "loom",
        "mapping": None,
        "store": "loom",
        **(
            {"store_spec": spec.model_dump(mode="json")}
            if spec is not None and _admin_of_every(ns_views)
            else {}
        ),
    }


def _admin_of_every(ns_views: list[dict[str, Any]]) -> bool:
    """Whether the caller administers every namespace of a binding, as the listing shows
    them, or calls with auth off: who is shown the binding's store spec."""
    return current_auth() is None or (
        bool(ns_views) and all(v["held_role"] == "admin" for v in ns_views)
    )


@dataclasses.dataclass(frozen=True)
class CredentialFacts:
    """A tracker source as the credential inventory lists it, from what the listing
    reads: its name, where its entry comes from (`config`, `registry`), the tracker
    namespaces it feeds, how it is read (`mapping`, `views`, or `loom` for a binding on
    Loom's store that keeps its credential) and its feed's last run. `feed` is None when no
    run was reported, and always for `loom`; `feed_read` is false when the report could
    not be read, which says nothing of a run."""

    org: str
    name: str
    origin: str
    namespaces: tuple[str, ...]
    mode: str
    feed: dict[str, Any] | None
    feed_read: bool


async def credential_facts(
    org: str | None, names: Collection[str] | None = None
) -> list[CredentialFacts]:
    """Each tracker source of `org`, or of every org with None, that holds a credential, in
    (org, name) order; with `names`, only the sources so named, whose feeds alone are read.
    A source on an external database holds one. A binding on Loom's store has no feed, and
    holds one only where its registry row keeps the external database it switched from,
    for switching back: its endpoint has no host, so the row is read for it."""
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    await registry_sources.refresh_db_sources()
    held = registry_sources.by_name()

    def holds_credential(ep: Any) -> bool:
        if ep.store != "loom":
            return True
        row = held.get((ep.org, ep.name))
        return row is not None and bool(row.host)

    every = sources.endpoints().values() if org is None else sources.endpoints_for(org).values()
    by_org: dict[str, list[Any]] = {}
    for ep in every:
        if (
            ep.org
            and (org is None or ep.org == org)
            and (names is None or ep.name in names)
            and holds_credential(ep)
        ):
            by_org.setdefault(ep.org, []).append(ep)
    fed: dict[str, list[str]] = {}
    for (entry_org, ns), entry in sources.namespace_entries().items():
        if entry_org in by_org:
            fed.setdefault(entry.source, []).append(ns)
    out: list[CredentialFacts] = []
    for one in sorted(by_org):
        endpoints = sorted(by_org[one], key=lambda ep: ep.name)
        external = sorted({ep.name for ep in endpoints if ep.store != "loom"})
        feeds = await _feed_views(one, external)
        out += [
            CredentialFacts(
                org=one,
                name=ep.name,
                origin=sources.source_origin(ep.key),
                namespaces=tuple(sorted(fed.get(ep.key, ()))),
                mode="loom" if ep.store == "loom" else "mapping" if ep.mapping_json else "views",
                feed=None if feeds is None else feeds.get(ep.name),
                feed_read=feeds is not None,
            )
            for ep in endpoints
        ]
    return out


def _mapping_view(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    import json

    try:
        out = json.loads(raw)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


async def _none() -> dict[str, Any]:
    return {}


# ---- the write ops ---------------------------------------------

# `tracker-<team>` or `qa-<team>`
_NS_RE = re.compile(r"^(?:tracker|qa)-[a-z0-9][a-z0-9-]{1,62}$")
# `Org/repo`, read with `fullmatch`; a part is at most 100 characters, the bound of a
# GitHub repository name (`server.core.github_values.repository`).
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


def _require_self_service() -> None:
    from server.settings import settings

    if not bool(settings.tracker_self_service_enabled):
        raise ValidationError(
            "registering tracker sources from the page is off on this deployment "
            "(LOOM_TRACKER_SELF_SERVICE_ENABLED); ask the operator",
            code="SELF_SERVICE_OFF",
        )


def _repos(sent: list[str], where: str) -> list[str]:
    """The `repos` entries sent at `where`, as they are stored: stripped, the empty ones
    dropped, sorted, each once. An entry that is not Org/repo is refused by its position
    in the list as sent: an entry is any text, so the refusal holds no part of it."""
    kept: set[str] = set()
    for i, entry in enumerate(sent):
        repo = entry.strip()
        if not repo:
            continue
        if not _REPO_RE.fullmatch(repo):
            raise ValidationError(
                f"{where}.{i} must be Org/repo, each part at most 100 characters",
                code="BAD_REPO",
            )
        kept.add(repo)
    return sorted(kept)


_STANDARD_AUDIENCE = "{ns} is a standard tracker namespace; an audience applies to a restricted one"


def _restricted_spec(src: DbSource, name: str, ns: str) -> dict[str, Any]:
    """The registry spec of `ns`, which must be a restricted namespace of source `name`."""
    spec = src.namespaces.get(ns)
    if spec is None:
        raise ValidationError(
            f"{quoted_name(ns)} is not a namespace of tracker source {name!r}",
            code="NOT_A_NAMESPACE",
        )
    if not spec.get("restricted"):
        raise ValidationError(_STANDARD_AUDIENCE.format(ns=quoted_name(ns)), code="BAD_AUDIENCE")
    return spec


def _namespace_specs(input: Any) -> list[dict[str, Any]]:
    """Validated namespace specs: names, repositories, restricted, join rule, and a
    restricted namespace's audience."""
    specs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, spec in enumerate(input.namespaces):
        ns = str(spec.namespace).strip()
        if not _NS_RE.match(ns):
            raise ValidationError(
                f"{ns!r} is not a tracker namespace name "
                "(tracker-<team>, lower-case letters, digits, -)",
                code="BAD_NAMESPACE",
            )
        if ns in seen:
            raise ValidationError(f"{ns} is named twice", code="BAD_NAMESPACE")
        seen.add(ns)
        if spec.audience is not None and not spec.restricted:
            raise ValidationError(
                _STANDARD_AUDIENCE.format(ns=quoted_name(ns)), code="BAD_AUDIENCE"
            )
        specs.append(
            {
                "namespace": ns,
                "repos": _repos(spec.repos, f"namespaces.{n}.repos"),
                "restricted": bool(spec.restricted),
                "join_policy": str(spec.join_policy or ""),
                "audience": spec.audience.model_dump() if spec.audience is not None else None,
            }
        )
    if not specs:
        raise ValidationError("at least one namespace must read the source", code="BAD_NAMESPACE")
    return specs


async def _admit_namespace(org: str, spec: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse a namespace in use, and a standard one over a soft-deleted restricted name:
    the name keeps its restriction (`take_back.kept_join_rule`), and a tracker
    namespace's restriction also decides what its source reads. A name a scoped token does
    not write is refused first (`namespace.refuse_unreached_name`), so a free and a taken
    one outside its reach answer alike. Returns the soft-deleted row the add takes the
    name back from, or None."""
    from server.identity.app.registration import namespace_row
    from server.identity.domain.take_back import kept_join_rule, soft_deleted

    ns = spec["namespace"]
    await namespace_ops.refuse_unreached_name(org, ns, acting_subject(org))
    if await _namespace_taken(org, ns):
        raise ValidationError(f"{ns} is already in use", code="NAMESPACE_TAKEN")
    row = await namespace_row(org, ns)
    if not spec["restricted"] and kept_join_rule(row):
        raise ValidationError(
            f"{ns} was restricted: add it with restricted: true, or name another namespace",
            code="BAD_NAMESPACE",
        )
    return row if soft_deleted(row) else None


def _join_policy(spec: dict[str, Any], replaces: dict[str, Any] | None) -> str:
    """A namespace's join rule: `approval` for a restricted one, or the `closed` rule of
    the soft-deleted restricted row it takes back; otherwise the spec's own rule, `open`
    by default."""
    from server.identity.domain.take_back import kept_join_rule

    if spec["restricted"]:
        return kept_join_rule(replaces) or "approval"
    return str(spec["join_policy"] or "open")


async def _namespace_taken(org: str, namespace: str) -> bool:
    from server.identity.app.registration import namespace_claimable
    from server.tracker.domain import sources

    if sources.namespace_entry(org, namespace) is not None:
        return True
    return not await namespace_claimable(org, namespace, kinds=("tracker", "qa"))


async def _probe_or_refuse(
    *,
    host: str,
    port: int,
    secure: bool,
    database: str,
    user: str,
    password: str,
    key: str,
    refuse_contract: bool = True,
    mapping: Any | None = None,
) -> Any:
    """The three mechanical gates: public host, read-only credential, the record contract — or,
    with a `mapping`, the mapping over the team's own tables. Returns (probe, report); raises a
    ValidationError a person can act on. With `refuse_contract=False` (a dry run) a schema that
    fails the contract comes back as the report — the one refusal a form shows table by table
    rather than as a sentence."""
    from server.tracker.app import onboarding

    why = await onboarding.host_refusal(host)
    if why:
        raise ValidationError(why, code="HOST_REFUSED")
    try:
        probe = await onboarding.probe_credential(
            host=host,
            port=port,
            secure=secure,
            database=database,
            user=user,
            password=password,
            mapping=mapping,
        )
    except onboarding.HostRefused as e:  # The name changed its answer since the check above
        raise ValidationError(str(e), code="HOST_REFUSED") from None
    except onboarding.ReadonlyModeError as e:  # Reachable, but unusable
        raise ValidationError(str(e), code="CREDENTIAL_READONLY_MODE") from None
    except onboarding.ProbeError as e:
        raise ValidationError(str(e), code="SOURCE_UNREACHABLE") from None
    if not probe.grants.read_only:
        raise ValidationError(probe.grants.refusal(user), code="CREDENTIAL_NOT_READONLY")
    if mapping is not None:
        mapped = _mapped_report_or_refuse(key, database, user, mapping, probe, refuse_contract)
        feature_sample.advertise(mapped, probe.feature_samples)
        return probe, mapped
    report = probe.report(key, database)
    feature_sample.advertise(report, probe.feature_samples)
    if not report.ok and refuse_contract:
        raise ValidationError(
            f"{database} does not meet the record contract: {report.summary()} "
            "(docs/features/tracker/record-contract.md)",
            code="CONTRACT_FAILED",
        )
    # The columns are right but a row cannot be read through
    # the view with this credential — every read would fail after "Ready"
    blocked = {t: why for t, why in probe.unreadable.items() if t in record_contract.REQUIRED}
    if report.ok and blocked:
        denied = [t for t, why in blocked.items() if why.startswith("access denied")]
        fix = (
            f"recreate the views as `CREATE OR REPLACE VIEW {database}.<table> DEFINER = "
            f"CURRENT_USER SQL SECURITY DEFINER AS …` so {user!r} needs SELECT on the views "
            "only (a plain view reads with the reader's own privileges)"
            if denied
            else "check the views select without error"
        )
        raise ValidationError(
            f"{user!r} sees the views but cannot read a row through "
            + ", ".join(f"{t} ({why})" for t, why in sorted(blocked.items()))
            + f": {fix}",
            code="VIEWS_NOT_READABLE",
        )
    return probe, report


def _mapped_report_or_refuse(
    key: str, database: str, user: str, mapping: Any, probe: Any, refuse_contract: bool
) -> Any:
    """The mapping checked over the tables it names, and one
    row read through each mapped projection with the credential."""

    report = probe.report(key, database, mapping)
    if not report.ok and refuse_contract:
        raise ValidationError(
            f"the mapping does not fit {database}: {report.summary()}", code="MAPPING_FAILED"
        )
    if report.ok and probe.unreadable:
        denied = sorted(
            {
                mapping.tables[t].source
                for t, why in probe.unreadable.items()
                if why.startswith("access denied") and t in mapping.tables
            }
        )
        fix = (
            "grant it SELECT on " + ", ".join(denied)
            if denied
            else "check each mapped column reads as the type loom expects"
        )
        raise ValidationError(
            f"{user!r} cannot read a row through "
            + ", ".join(f"{t} ({why})" for t, why in sorted(probe.unreadable.items()))
            + f": {fix}",
            code="VIEWS_NOT_READABLE",
        )
    return report


async def _make_admin(org: str, namespace: str, subject: str) -> None:
    from server.identity.app.registration import grant_self_admin

    await grant_self_admin(org, namespace, subject)


async def _register_namespaces(
    org: str, specs: list[dict[str, Any]], taken_back: dict[str, dict[str, Any] | None]
) -> None:
    """Write the directory rows `_planned_namespaces` answers. `taken_back`: each
    namespace's soft-deleted row the add takes back (`_admit_namespace`)."""
    from server.tracker.app.registry import ensure_tracker_registered

    for spec in specs:
        replaces = taken_back.get(spec["namespace"])
        await ensure_tracker_registered(
            org,
            spec["namespace"],
            classification="restricted" if spec["restricted"] else "standard",
            join_policy=_join_policy(spec, replaces),
            taken_back=replaces is not None,
        )


async def _admissible(
    input: Any,
) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any] | None]]:
    """The checks of `tracker.source.add` that read only loom: self-service,
    org, name, namespaces, no clash within the org, the quota. Returns (name, specs, the
    soft-deleted rows taken back)."""
    from server.settings import settings
    from server.tracker.app import registry_sources

    _require_self_service()
    _require_same_org(input.org)
    name = str(input.name).strip().lower()
    if not SOURCE_NAME_RE.fullmatch(name):
        raise ValidationError(
            "source name: 2–32 lower-case letters, digits, - or _, starting with a letter",
            code="BAD_NAME",
        )
    specs = _namespace_specs(input)
    await registry_sources.refresh_db_sources(force=True)
    _require_name_free(input.org, name)
    taken_back = {spec["namespace"]: await _admit_namespace(input.org, spec) for spec in specs}
    cap = int(settings.tracker_self_service_max_sources)
    if await registry_sources.active_count(input.org) >= cap:
        raise ValidationError(
            f"this org already holds {cap} self-service tracker sources; retire one or ask the "
            "operator to raise LOOM_TRACKER_SELF_SERVICE_MAX_SOURCES",
            code="SOURCE_QUOTA",
        )
    return name, specs, taken_back


def _require_name_free(org: str, name: str) -> None:
    """Refuse a source name the org's source map or the registry, as last read, holds."""
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    if sources.key_for(org, name) is not None or registry_sources.find(org, name) is not None:
        raise ValidationError(
            f"a tracker source named {name!r} already exists", code="SOURCE_EXISTS"
        )


def _planned_namespaces(
    specs: list[dict[str, Any]], taken_back: dict[str, dict[str, Any] | None]
) -> list[dict[str, Any]]:
    """What `_register_namespaces` writes: the answer of an add and of its dry run."""
    out: list[dict[str, Any]] = []
    for spec in specs:
        restricted = bool(spec["restricted"])
        out.append(
            {
                "namespace": spec["namespace"],
                "repos": spec["repos"],
                "classification": "restricted" if restricted else "standard",
                "join_policy": _join_policy(spec, taken_back.get(spec["namespace"])),
                # a restricted namespace without one serves nothing
                **({"audience": spec["audience"]} if restricted else {}),
            }
        )
    return out


def _require_store_inputs(input: TrackerSourceAddInput) -> None:
    """Each store takes its own inputs: Loom's store a spec and no endpoint, credential or
    mapping; an external one its host, database and user."""
    if input.store == "loom":
        sent = (input.host, input.database, input.user, input.password)
        if any(str(v).strip() for v in sent) or input.mapping is not None:
            raise ValidationError(
                "store loom takes no host, credential or mapping", code="BAD_INPUT"
            )
        if input.store_spec is None:
            raise ValidationError(store_loom.NEEDS_READ_NAMESPACES, code="BAD_INPUT")
        return
    if not all(str(v).strip() for v in (input.host, input.database, input.user)):
        raise ValidationError(
            "host, database and user are required for store external", code="BAD_INPUT"
        )
    if input.store_spec is not None:
        raise ValidationError("store_spec applies to store loom only", code="BAD_INPUT")


async def _require_store_fleet(spec: store_loom.StoreSpec) -> None:
    """The fleet gate of every write that puts a binding on Loom's store: an add, a switch,
    or a spec change of one. An older replica reads every registry row as external, so no
    such row is written before every live replica reads them; and one that reads no link
    table reads a spec with one as a spec that does not parse, so such a spec waits for
    every live replica to read link tables. Every other write keeps the store its row
    names."""
    from server.auth import machines
    from server.core import ch

    migration = (
        store_loom.LINK_TABLES_MIGRATION
        if store_loom.reads_links(spec)
        else store_loom.TRACKER_STORE_MIGRATION
    )
    await machines.require_fleet(ch.get_client(), migration)


async def _check_store_spec(org: str, spec: store_loom.StoreSpec) -> None:
    """Refuse a spec this binding may not read: too many read namespaces, a mirror, code
    store or derived one, one the caller does not administer (or that does not exist, in
    the same words), a kind that is no source kind or keeps no numbered items, an address
    outside the kind's, or a relation `_check_relations` refuses."""
    from server.auth.fail_closed import note_answered_unverified
    from server.knowledge.domain import kinds

    names = list(spec.read_namespaces)
    cap = int(settings.knowledge_search_max_namespaces)
    if len(names) > cap:
        raise ValidationError(
            f"store_spec.read_namespaces names {len(names)} namespaces; the limit is {cap} "
            "(knowledge_search_max_namespaces)",
            code="BAD_STORE_SPEC",
        )
    for ns in names:
        if naming.is_reserved_name(ns):
            raise ValidationError(
                f"{quoted_name(ns)} is a mirror, code store or derived namespace; name the "
                "namespace it serves",
                code="BAD_STORE_SPEC",
            )
    verdicts = await asyncio.gather(*(authz.row_reach(org, ns, Role.ADMIN) for ns in names))
    for ns, ok in zip(names, verdicts, strict=True):
        if not ok:
            if ok is None:
                note_answered_unverified()
            subject, _ = current_caller()
            raise AuthInsufficientError(
                f"principal {quoted_name(subject)} does not administer read namespace"
                f" {quoted_name(ns)}"
            )
    for family, fs in (spec.kinds or {}).items():
        found = kinds.spec(fs.kind)
        if found is None:
            raise ValidationError(
                f"store_spec.kinds.{family}.kind {fs.kind!r} is not a source kind",
                code="BAD_STORE_SPEC",
            )
        # a family's template reads the number its kind's item addresses end in
        if found.numbered is None:
            raise ValidationError(
                f"store_spec.kinds.{family}.kind {fs.kind!r} keeps no numbered items: "
                "its item addresses carry no number",
                code="BAD_STORE_SPEC",
            )
        root = found.numbered.root
        if not fs.address.startswith(root):
            raise ValidationError(
                f"store_spec.kinds.{family}.address must start with {root!r}",
                code="BAD_STORE_SPEC",
            )
    await _check_relations(org, spec)


async def _check_relations(org: str, spec: store_loom.StoreSpec) -> None:
    """Refuse a relation the spec reads, of an edge type or of a link table, that is a
    decision relation, that no read namespace registers or that one registers as a derived
    rule, and a link attribute a link table reads that its relation declares in no read
    namespace that registers it."""
    from server.identity.app.namespace_ontology import load_relations_of
    from server.identity.domain.relations import declared_attribute, is_reserved

    linked = {t: d.explode_links for t, d in spec.tables.items() if d.explode_links is not None}
    wanted = {*(spec.relations or {}).values(), *linked.values()}
    # Only decision lineage writes a decision relation, and the bulk `edges` read cannot
    # tell its rows from another writer's, as one item's read does.
    decisions = sorted(r for r in wanted if is_reserved(r))
    if decisions:
        raise ValidationError(
            f"relation {decisions[0]!r} is a decision relation, which only decision lineage "
            "writes; a binding reads item links only",
            code="BAD_STORE_SPEC",
        )
    if not wanted:
        return
    registered = await load_relations_of(org, list(spec.read_namespaces))
    held = {r for ix in registered.values() for r in ix.relations}
    missing = sorted(wanted - held)
    if missing:
        raise ValidationError(
            f"relation {missing[0]!r} is not registered in any read namespace",
            code="BAD_STORE_SPEC",
        )
    # a rule's links are computed at read: the binding reads stored links only
    rules = sorted(wanted & {n for ix in registered.values() for n in ix.derived_names})
    if rules:
        raise ValidationError(
            f"relation {rules[0]!r} is a derived rule of a read namespace; a binding "
            "reads stored links only",
            code="BAD_STORE_SPEC",
        )
    for table, relation in sorted(linked.items()):
        defs = [d for ix in registered.values() if (d := ix.get(relation)) is not None]
        for attribute in store_loom.link_attributes(spec.tables[table]):
            if not any(declared_attribute(d, attribute) for d in defs):
                raise ValidationError(
                    f"store_spec.tables.{table}: relation {relation!r} declares no attribute "
                    f"{attribute!r} in any read namespace",
                    code="BAD_STORE_SPEC",
                )


async def _write_source(
    input: TrackerSourceAddInput,
    name: str,
    specs: list[dict[str, Any]],
    src: DbSource,
    subject: str,
    *,
    password: str | None,
    after_store: Callable[[], None] | None = None,
) -> dict[str, dict[str, Any] | None]:
    """Store an add's source and its namespaces under the account claims sign-up and
    register hold and the source's claim, checking the names again (the checks before
    took time): the grants first, then the taken-back names and the row, then the fresh
    namespaces. `after_store` runs once the registry holds the row. Returns the
    soft-deleted rows the names were taken back from."""
    from server.tracker.app import registry_sources

    namespaces = [spec["namespace"] for spec in specs]
    async with accounts_change(input.org, namespaces), source_change(input.org, name):
        await _read_registry_or_refuse()
        _require_name_free(input.org, name)
        taken_back = {spec["namespace"]: await _admit_namespace(input.org, spec) for spec in specs}
        # The grants first: a replica that has not loaded the source yet sees them in use.
        if subject:
            for spec in specs:
                await _make_admin(input.org, spec["namespace"], subject)
        # A name taken back before the source: no pass writes its soft-deleted row again.
        back = [spec for spec in specs if taken_back[spec["namespace"]] is not None]
        stored = False

        async def _store() -> None:
            nonlocal stored
            await _register_namespaces(input.org, back, taken_back)
            await registry_sources.insert_source(src, password=password)
            stored = True

        # To its end within the claims: a put-back is sent only once the take-backs ended,
        # and an add cut short once its source landed keeps the names.
        try:
            await to_its_end_within_claims(_store(), name=f"tracker.source.add {name}")
        except BaseException:
            if not stored:  # deleted again, so the add can be retried
                from server.identity.app.registration import put_back

                await put_back(taken_back.values())
            raise
        await registry_sources.refresh_db_sources(force=True)
        if after_store is not None:
            after_store()
        fresh = [spec for spec in specs if taken_back[spec["namespace"]] is None]
        await _register_namespaces(input.org, fresh, taken_back)
    return taken_back


def _stored_namespaces(specs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        s["namespace"]: {
            "repos": s["repos"],
            "restricted": s["restricted"],
            "join_policy": s["join_policy"],
            **({"audience": s["audience"]} if s["audience"] is not None else {}),
        }
        for s in specs
    }


def _spelled(spec: store_loom.StoreSpec | None, containers: Iterable[str]) -> list[str]:
    """`containers` as the binding's addresses spell them (`store_loom.spelled`): a display
    spelling such as `Acme/Widgets` reads the items of `acme/widgets`. Sorted, each once."""
    return sorted({store_loom.spelled(spec, c) for c in containers})


def _spelled_namespace(spec: store_loom.StoreSpec, ns: dict[str, Any]) -> dict[str, Any]:
    """A namespace spec of a binding on Loom's store, its repositories and its audience's
    containers `_spelled`."""
    audience = ns["audience"]
    if audience is not None:
        audience = {**audience, "containers": _spelled(spec, audience["containers"])}
    return {**ns, "repos": _spelled(spec, ns["repos"]), "audience": audience}


def _respelled(entry: dict[str, Any], spelling: dict[str, list[str]]) -> dict[str, Any]:
    """A stored namespace `entry` with its repositories and audience containers as
    `spelling` holds them."""
    out = {**entry, "repos": spelling["repos"]}
    if (audience := entry.get("audience")) is not None:
        out["audience"] = {**audience, "containers": spelling["containers"]}
    return out


def _on_loom(src: DbSource, spec: store_loom.StoreSpec) -> dict[str, dict[str, Any]]:
    """The namespace entries of `src` read from Loom's store with `spec`: the repositories
    and audience containers `_spelled`, as an add on Loom's store stores them and every
    build reads them. A binding that keeps an external database keeps them as the database
    spells them under `DATABASE_SPELLING`, which `_on_database` restores. An entry that lost
    that spelling (`_lost_spelling`) stays without it, so a switch back still refuses."""
    lost = _lost_spelling(src)
    out: dict[str, dict[str, Any]] = {}
    for ns, entry in src.namespaces.items():
        audience = entry.get("audience")
        kept = entry.get(DATABASE_SPELLING) or {
            "repos": entry["repos"],
            "containers": audience["containers"] if audience is not None else [],
        }
        spelled = _respelled(entry, {part: _spelled(spec, kept[part]) for part in kept})
        out[ns] = {**spelled, DATABASE_SPELLING: kept} if src.host and ns not in lost else spelled
    return out


def _on_database(src: DbSource) -> dict[str, dict[str, Any]]:
    """The namespace entries of `src` read from its external database: as the database
    spells them again, where a switch to Loom's store kept that spelling (`_on_loom`)."""
    out: dict[str, dict[str, Any]] = {}
    for ns, entry in src.namespaces.items():
        own = {k: v for k, v in entry.items() if k != DATABASE_SPELLING}
        kept = entry.get(DATABASE_SPELLING)
        out[ns] = _respelled(own, kept) if kept is not None else own
    return out


def _lost_spelling(src: DbSource) -> set[str]:
    """The namespaces of `src` whose entry lost its external database's spelling to a
    registry write by a release that keeps no `DATABASE_SPELLING`: those without it while
    `src` reads Loom's store with a spec whose kinds lower-case containers, and keeps an
    external database. Under a spec that keeps containers as given, Loom's spelling is the
    database's, so none is lost."""
    if src.store != "loom" or not src.host:
        return set()
    if not store_loom.lower_cases(store_loom.parse_spec(src.store_spec_json)):
        return set()
    return {ns for ns, entry in src.namespaces.items() if DATABASE_SPELLING not in entry}


def _require_database_spelling(src: DbSource, spec: store_loom.StoreSpec | None) -> None:
    """Refuse (`DATABASE_SPELLING_LOST`) a switch of `src` to its external database (`spec`
    None), or to a `spec` whose kinds keep containers as given, when an entry lost the
    database's spelling (`_lost_spelling`): either would read the lower-cased spelling that
    is left, which matches no row there. A spec that lower-cases containers loses nothing
    more, and is served."""
    if not _lost_spelling(src) or (spec is not None and store_loom.lower_cases(spec)):
        return
    raise ValidationError(
        f"{src.name!r} no longer keeps its external database's spelling of its repositories, "
        "which a registry write by an earlier release removed, and this change would read "
        "them lower-cased; it keeps serving from Loom's store, with a store_spec whose kinds "
        "lower-case containers. To read the external database again, remove it with "
        "tracker.source.remove, which deletes its tracker namespaces and their grants, and "
        "add it again",
        code="DATABASE_SPELLING_LOST",
    )


async def _add_on_loom(
    input: TrackerSourceAddInput,
    name: str,
    specs: list[dict[str, Any]],
    taken_back: dict[str, dict[str, Any] | None],
) -> TrackerSourceAddOutput:
    """`tracker.source.add` with `store: loom`: the spec filled with its defaults and
    checked, the namespaces' repositories and audience containers `_spelled`, then the same
    claims, grants and registration as an external source, with no endpoint, credential or
    cached report."""
    from server.tracker.domain import sources

    assert input.store_spec is not None
    await _require_store_fleet(input.store_spec)
    spec = store_loom.filled(input.store_spec)
    await _check_store_spec(input.org, spec)
    specs = [_spelled_namespace(spec, s) for s in specs]
    report = store_loom.report(spec)
    subject = acting_subject(input.org)
    common: dict[str, Any] = {
        "name": name,
        "host": "",
        "database": "",
        "contract": _contract_shown(report, name),
        "my_role": "admin" if subject else "",
        "store": "loom",
        "store_spec": spec,
    }
    if input.dry_run:
        return TrackerSourceAddOutput(
            **common,
            namespaces=_planned_namespaces(specs, taken_back),
            dry_run=True,
            written=False,
        )
    src = sources.DbSource(
        org=input.org,
        name=name,
        host="",
        port=0,
        secure=True,
        database="",
        user="",
        password="",
        namespaces=_stored_namespaces(specs),
        created_by=subject,
        store="loom",
        store_spec_json=spec.stored,
    )
    taken_back = await _write_source(input, name, specs, src, subject, password=None)
    return TrackerSourceAddOutput(**common, namespaces=_planned_namespaces(specs, taken_back))


async def handle_tracker_source_add(input: TrackerSourceAddInput) -> TrackerSourceAddOutput:
    from server.identity.app.registration import refuse_platform_creator
    from server.tracker.domain import sources

    _require_store_inputs(input)
    subject = acting_subject(input.org)
    # Its creator administers each namespace the source registers (`_make_admin`).
    refuse_platform_creator(subject)
    name, specs, taken_back = await _admissible(input)
    if input.store == "loom":
        return await _add_on_loom(input, name, specs, taken_back)
    key = sources.registry_key(input.org, name)
    host = sources.host_of(str(input.host))
    dry_run = bool(input.dry_run)
    mp = _parsed_mapping(input.mapping)
    probe, report = await _probe_or_refuse(
        host=host,
        port=int(input.port),
        secure=bool(input.secure),
        database=str(input.database),
        user=str(input.user),
        password=str(input.password),
        key=key,
        refuse_contract=not dry_run,
        mapping=mp,
    )
    if dry_run:
        # Every gate ran, nothing was written; a failing schema
        # comes back with the views that would meet the contract
        return TrackerSourceAddOutput(
            name=name,
            host=host,
            database=str(input.database),
            namespaces=_planned_namespaces(specs, taken_back),
            contract=_contract_shown(report, name),
            roles=list(probe.grants.roles),
            my_role="admin" if subject else "",
            dry_run=True,
            written=False,
            view_templates=record_contract.view_templates(report) if mp is None else {},
            audiences=await _add_audiences(
                input.org, key, str(input.database), report, specs, stored=False
            ),
        )
    src = sources.DbSource(
        org=input.org,
        name=name,
        host=host,
        port=int(input.port),
        secure=bool(input.secure),
        database=str(input.database),
        user=str(input.user),
        password=str(input.password),
        namespaces=_stored_namespaces(specs),
        created_by=subject,
        mapping_json=mp.to_json() if mp is not None else "",
    )
    taken_back = await _write_source(
        input,
        name,
        specs,
        src,
        subject,
        password=src.password,
        after_store=lambda: contract_reports.remember(key, report),
    )
    return TrackerSourceAddOutput(
        name=name,
        host=host,
        database=str(input.database),
        namespaces=_planned_namespaces(specs, taken_back),
        contract=_contract_shown(report, name),
        roles=list(probe.grants.roles),
        my_role="admin" if subject else "",
        audiences=await _add_audiences(
            input.org, key, str(input.database), report, specs, stored=True
        ),
    )


async def _add_audiences(
    org: str,
    key: str,
    database: str,
    report: Any,
    specs: list[dict[str, Any]],
    *,
    stored: bool,
) -> list[AudienceCheck]:
    """The audience check of each restricted namespace an add names, whose caller becomes
    the admin of them all; the declared containers are read only from a `stored` source."""
    entries = [
        NamespaceEntry(
            org=org,
            namespace=s["namespace"],
            source=key,
            repos=tuple(s["repos"]),
            restricted=bool(s["restricted"]),
            audience=Audience.model_validate(s["audience"]) if s["audience"] is not None else None,
        )
        for s in specs
    ]
    deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
    return await audience_checks(
        key,
        database,
        report,
        entries,
        admin={e.namespace for e in entries},
        deadline=deadline,
        stored=stored,
    )


def _parsed_mapping(raw: Any) -> Any:
    """A submitted or stored mapping, parsed; None for none."""
    from server.tracker.domain import mapping

    try:
        return mapping.parse(raw)
    except (mapping.MappingError, ValueError, TypeError) as e:
        raise ValidationError(f"mapping: {e}", code="BAD_MAPPING") from None


async def handle_tracker_source_inspect(
    input: TrackerSourceInspectInput,
) -> TrackerSourceInspectOutput:
    """Connect with the read-only credential and say what the
    database holds — its tables and columns — and a first mapping onto loom's
    logical model. Writes nothing; the same host and credential gates as add."""
    from server.tracker.app import onboarding
    from server.tracker.domain import automap, sources

    _require_self_service()
    _require_same_org(input.org)
    # Before a source name is resolved or a host connected to: a refused entry reaches neither.
    repos = _repos(input.repos, "repos")
    if str(input.name or "").strip():
        name = str(input.name).strip().lower()
        _, src = await _authority(input.org, name, "one")
        if src.store == "loom":
            raise ValidationError(
                f"{name!r} reads Loom's store; tracker.source.check reports on it",
                code="NOT_EXTERNAL",
            )
        host, port, secure, database = src.host, src.port, src.secure, src.database
        user, password = src.user, _stored_password(src)
    else:
        if not all(str(v).strip() for v in (input.host, input.database, input.user)):
            raise ValidationError("host, database and user are required", code="BAD_INPUT")
        host, port, secure = sources.host_of(str(input.host)), int(input.port), bool(input.secure)
        database, user, password = str(input.database), str(input.user), str(input.password)
    why = await onboarding.host_refusal(host)
    if why:
        raise ValidationError(why, code="HOST_REFUSED")
    try:
        probe = await onboarding.probe_credential(
            host=host,
            port=port,
            secure=secure,
            database=database,
            user=user,
            password=password,
            inspect=True,
        )
    except onboarding.HostRefused as e:
        raise ValidationError(str(e), code="HOST_REFUSED") from None
    except onboarding.ReadonlyModeError as e:
        raise ValidationError(str(e), code="CREDENTIAL_READONLY_MODE") from None
    except onboarding.ProbeError as e:
        raise ValidationError(str(e), code="SOURCE_UNREACHABLE") from None
    if not probe.grants.read_only:
        raise ValidationError(probe.grants.refusal(user), code="CREDENTIAL_NOT_READONLY")
    proposal = automap.propose(probe.tables, database=database, repos=repos)
    return TrackerSourceInspectOutput(
        host=host,
        database=database,
        tables=probe.tables,
        roles=list(probe.grants.roles),
        proposal=proposal,
    )


async def handle_tracker_source_set_mapping(
    input: TrackerSourceSetMappingInput,
) -> TrackerSourceSetMappingOutput:
    """Change a registered tracker's mapping — the same
    checks as add (mapping over the live tables, a row read through each),
    then a new version of its registry row, written under the source's claim from the
    row as stored then (`_require_as_checked`). `mapping: null` returns it to
    the views case. With `store` or `store_spec`, switch the store it reads
    (`_switch_store`)."""
    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "every")
    if input.store is not None or input.store_spec is not None:
        return await _switch_store(input, name, key, src)
    if input.allow_address_ids:
        raise ValidationError("allow_address_ids applies to store loom only", code="BAD_INPUT")
    if src.store == "loom":
        raise ValidationError(
            f"{name!r} reads Loom's store, which takes no mapping", code="NOT_EXTERNAL"
        )
    mp = _parsed_mapping(input.mapping)
    dry_run = bool(input.dry_run)
    _probe, report = await _probe_or_refuse(
        host=src.host,
        port=src.port,
        secure=src.secure,
        database=src.database,
        user=src.user,
        password=_stored_password(src),
        key=key,
        refuse_contract=not dry_run,
        mapping=mp,
    )
    if not dry_run:
        async with source_change(input.org, name):
            stored = await _stored(src)
            _require_as_checked(stored, src, probed=True)
            remapped = dataclasses.replace(
                stored, mapping_json=mp.to_json() if mp is not None else ""
            )
            await to_its_end_within_claims(
                registry_sources.insert_source(remapped),
                name=f"tracker.source.set_mapping {name}",
            )
            await registry_sources.refresh_db_sources(force=True)
            contract_reports.remember(key, report)
    return TrackerSourceSetMappingOutput(
        name=name, contract=_contract_shown(report, name), dry_run=dry_run, written=not dry_run
    )


STORE_SWITCH_EVENT = "tracker.source.store_switch"


async def _switch_store(
    input: TrackerSourceSetMappingInput, name: str, key: str, src: DbSource
) -> TrackerSourceSetMappingOutput:
    """Switch the store the binding `src` reads to `input.store` (its own store when only
    `store_spec` is sent), keeping the other store's settings on the row for switching
    back: Loom's store after the same checks as an add of its spec, and once every replica
    reads such rows; the external database after the probe of its stored connection, with
    the mapping sent (an omitted one keeps the stored mapping, `null` returns to views).
    The namespaces' repositories and audience containers are stored as the target store
    spells them, which is what every build reads (`_on_loom`, `_on_database`), and a
    switch that would read a spelling the binding lost is refused
    (`_require_database_spelling`).
    One `tracker.source.store_switch` audit row per namespace is written, all in one
    insert, before the row, so no switch lands unrecorded. A registry write that then
    fails leaves rows that record an attempt: the registry row, not the audit rows, proves
    a switch. This process serves the switch from its next request; every other one from
    the next request it reads the row on."""
    from server.tracker.app import loom_reads, registry_sources

    target: Literal["external", "loom"] = input.store or (
        "loom" if src.store == "loom" else "external"
    )
    dry_run = bool(input.dry_run)
    follow: int | None = None
    spec: store_loom.StoreSpec | None = None
    sent = "mapping" in input.model_fields_set
    if target == "loom":
        if sent:  # `null` too, which asks to clear the mapping this switch keeps
            raise ValidationError("store loom takes no mapping", code="BAD_INPUT")
        spec = input.store_spec or store_loom.parse_spec(src.store_spec_json)
        if spec is None:
            raise ValidationError(store_loom.NEEDS_READ_NAMESPACES, code="BAD_STORE_SPEC")
        await _require_store_fleet(spec)
        spec = store_loom.filled(spec)
        _require_database_spelling(src, spec)
        await _check_store_spec(input.org, spec)
        report = store_loom.report_for(spec, name)
        follow = await loom_reads.ids_following_addresses(
            dataclasses.replace(src, namespaces=_on_loom(src, spec)), spec
        )
        if follow and not dry_run and not input.allow_address_ids:
            raise ValidationError(
                f"{follow} items of {name!r} have no stable host id yet, so their ids would "
                "change after a move or a later switch; retry once the source's sync has "
                "recorded their ids, or send allow_address_ids",
                code="IDS_FOLLOW_ADDRESSES",
                ids_follow_addresses=follow,
            )
        mapping_json, spec_json = src.mapping_json, spec.stored
    else:
        if input.store_spec is not None or input.allow_address_ids:
            raise ValidationError(
                "store_spec and allow_address_ids apply to store loom only", code="BAD_INPUT"
            )
        if not src.host:
            raise ValidationError(
                f"{name!r} keeps no external database to switch to", code="NO_EXTERNAL"
            )
        _require_database_spelling(src, None)
        mp = _parsed_mapping(input.mapping if sent else src.mapping_json)
        _probe, report = await _probe_or_refuse(
            host=src.host,
            port=src.port,
            secure=src.secure,
            database=src.database,
            user=src.user,
            password=_stored_password(src),
            key=key,
            refuse_contract=not dry_run,
            mapping=mp,
        )
        mapping_json = mp.to_json() if mp is not None else ""
        spec_json = src.store_spec_json
    out = TrackerSourceSetMappingOutput(
        name=name,
        contract=_contract_shown(report, name),
        dry_run=dry_run,
        written=not dry_run,
        store=target,
        store_spec=spec,
        ids_follow_addresses=follow,
    )
    if dry_run:
        return out
    subject = acting_subject(input.org) or "anonymous"
    async with source_change(input.org, name):
        stored = await _stored(src)
        _require_as_checked(stored, src, probed=True)
        _require_database_spelling(stored, spec)
        subject_of = {
            "name": name,
            "from": stored.store,
            "to": target,
            "store_spec_sha256": store_loom.spec_digest(spec) if spec is not None else "",
            "ids_follow_addresses": follow,
            "allow_address_ids": bool(input.allow_address_ids),
        }
        await audit.emit_strict_each(
            STORE_SWITCH_EVENT,
            org=input.org,
            namespaces=sorted(stored.namespaces),
            actor=subject,
            subject=subject_of,
            request_id=request_id_var.get() or "",
        )
        switched = dataclasses.replace(
            stored,
            store=target,
            store_spec_json=spec_json,
            mapping_json=mapping_json,
            namespaces=_on_loom(stored, spec) if spec is not None else _on_database(stored),
        )
        await to_its_end_within_claims(
            registry_sources.insert_source(switched),
            name=f"tracker.source.set_mapping {name}",
        )
        # before the refresh: this process serves its own switch from the next request
        registry_sources.forget_active(input.org, name)
        await registry_sources.refresh_db_sources(force=True)
        if target == "external":
            contract_reports.remember(key, report)
    return out


async def handle_tracker_source_set_audience(
    input: TrackerSourceSetAudienceInput,
) -> TrackerSourceSetAudienceOutput:
    """Declare which restricted rows one restricted namespace of a registered tracker
    reads. Refuses a namespace the source does not have (`NOT_A_NAMESPACE`), a standard
    one (`BAD_AUDIENCE`), and a caller who does not administer it. The answer carries
    `audience_check`, the check `tracker.source.check` shows an admin: what admits each
    restricted table the source provides, which declared containers no row carries, and
    values on a table with no `audience` column. Its findings refuse nothing. A new
    version of the registry row, read again after the check under the source's claim,
    carries every other namespace and the credential as they are stored then.
    `audience: null` removes it, and the namespace then serves nothing. A binding on
    Loom's store is checked against its stored spec's report, with no external read, and
    stores the containers as its addresses spell them (`_with_audience`)."""
    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "one")
    ns = str(input.namespace).strip()
    _restricted_spec(src, name, ns)
    auth = current_auth()
    if auth is not None:
        await _require_admin(auth, input.org, ns)
    audience = input.audience
    if src.store == "loom":
        stored_spec = store_loom.parse_spec(src.store_spec_json)
        report = store_loom.report(stored_spec) if stored_spec is not None else None
        if audience is not None:
            audience = audience.model_copy(
                update={"containers": _spelled(stored_spec, audience.containers)}
            )
        check = _audience_verdict(report, ns, audience, admin=True, present=_LOOM_UNSAMPLED)
    else:
        deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
        report = await _report_within(key, src.database, deadline)
        check = await audience_check(key, src.database, report, ns, audience, deadline=deadline)
    if not input.dry_run:
        async with source_change(input.org, name):
            # The check can take seconds: a write another admin made meanwhile (another
            # namespace's audience, a rotation) is in the row read here, and is kept.
            stored = await _stored(src)
            entry = _with_audience(stored, _restricted_spec(stored, name, ns), input.audience)
            await to_its_end_within_claims(
                registry_sources.insert_source(
                    dataclasses.replace(stored, namespaces={**stored.namespaces, ns: entry})
                ),
                name=f"tracker.source.set_audience {name}",
            )
            await registry_sources.refresh_db_sources(force=True)
    return TrackerSourceSetAudienceOutput(
        name=name,
        namespace=ns,
        audience=audience,
        check=check,
        dry_run=bool(input.dry_run),
        written=not input.dry_run,
    )


def _with_audience(
    src: DbSource, entry: dict[str, Any], audience: Audience | None
) -> dict[str, Any]:
    """The namespace `entry` of `src`, as its row holds it now, with `audience` as sent. On
    Loom's store the containers are `_spelled`, as every build reads them. An entry that
    keeps its external database's spelling (`_on_loom`) keeps them there too: one the entry
    already names, as a container or a repository, in the database's spelling even when
    sent as the listing spells it, and a new one as sent."""
    out = {k: v for k, v in entry.items() if k != "audience"}
    if audience is not None:
        out["audience"] = audience.model_dump()
    if src.store != "loom":
        return out
    spec = store_loom.parse_spec(src.store_spec_json)
    sent = list(audience.containers) if audience is not None else []
    if (kept := out.get(DATABASE_SPELLING)) is not None:
        named = (*kept["repos"], *kept["containers"])
        database_spelling_of = {store_loom.spelled(spec, c): c for c in named}
        containers = {database_spelling_of.get(store_loom.spelled(spec, c), c) for c in sent}
        out[DATABASE_SPELLING] = {**kept, "containers": sorted(containers)}
    return _respelled(out, {"repos": out["repos"], "containers": _spelled(spec, sent)})


# The dashboard shows `problem`: it says "private", as the Trackers list does.
_NO_AUDIENCE = (
    "private namespace {ns} declares no audience; it serves nothing until a namespace admin "
    "declares one"
)


def _remaining(deadline: float) -> float:
    return max(0.05, deadline - time.monotonic())


async def _report_within(key: str, database: str, deadline: float) -> Any:
    """The source's contract report: the cached one, else a check under `deadline`;
    None when the source does not answer in time."""
    cached = contract_reports.cached(key)
    if cached is not None:
        return cached
    try:
        return await asyncio.wait_for(contract.check_shared(key, database), _remaining(deadline))
    except Exception as e:  # noqa: BLE001 — the audience check reports what it could not read
        logger.warning("tracker audience check %s: no contract report: %s", key, type(e).__name__)
        return None


async def audience_check(
    key: str,
    database: str,
    report: Any,
    namespace: str,
    audience: Audience | None,
    *,
    deadline: float,
) -> AudienceCheck:
    """Whether a restricted namespace of the source keyed `key` serves under `audience`,
    and what each restricted table the source provides is admitted by, for an admin of the
    namespace. It fails only without an audience; declared containers no row carries are
    named. A read that fails or runs past `deadline` leaves a note."""
    containers = audience.containers if audience is not None else []
    present = await _containers_found(key, database, report, containers, deadline=deadline)
    return _audience_verdict(report, namespace, audience, admin=True, present=present)


async def audience_checks(
    key: str,
    database: str,
    report: Any,
    entries: Iterable[NamespaceEntry],
    *,
    admin: Collection[str],
    deadline: float,
    stored: bool = True,
) -> list[AudienceCheck]:
    """`audience_check` for every restricted namespace of `entries` that reads the source
    keyed `key`, with one read of the containers they declare; `admin` names those whose
    unmatched containers are listed. A source not `stored` yet (an add's dry run) has no
    credential to read the containers with: they are left unchecked."""
    restricted = sorted(
        (e for e in entries if e.source == key and e.restricted), key=lambda e: e.namespace
    )
    containers = sorted({c for e in restricted if e.audience for c in e.audience.containers})
    present = await _containers_found(
        key, database, report, containers, deadline=deadline, stored=stored
    )
    return [
        _audience_verdict(
            report, e.namespace, e.audience, admin=e.namespace in admin, present=present
        )
        for e in restricted
    ]


async def _containers_found(
    key: str,
    database: str,
    report: Any,
    containers: list[str],
    *,
    deadline: float,
    stored: bool = True,
) -> set[str] | str:
    """Which of `containers` the source's rows carry, or the note that says why they were
    not read."""
    if report is None:
        return "containers unchecked: the source did not answer"
    if not containers:
        return set()
    if not stored:
        return "containers unchecked: the source is not added yet"
    try:
        present = await asyncio.wait_for(
            source_health.containers_present(
                key, database, report, containers, max_execution_s=_remaining(deadline)
            ),
            _remaining(deadline),
        )
    except Exception as e:  # noqa: BLE001 — the check reports what it could not read
        return f"containers unchecked: {type(e).__name__}"
    if report.provides("slack_incidents") and restricted_repo("incident"):
        present.add(restricted_repo("incident"))  # it admits the incident lifecycle table
    return present


def _reach_words(r: Reach) -> str:
    """What admits a table, in the check's words: `containers`, `values`,
    `containers+values`, `configured container`, or `not covered`."""
    if r.whole:
        return "configured container"
    named = (("containers", r.containers), ("values", r.values))
    return "+".join(w for w, on in named if on) or "not covered"


def _audience_verdict(
    report: Any,
    namespace: str,
    audience: Audience | None,
    *,
    admin: bool,
    present: set[str] | str,
) -> AudienceCheck:
    """One namespace's check, from the source's report and the containers its rows carry
    (`present`, or the note that says why they were not read)."""
    if audience is None:
        return AudienceCheck(
            namespace=namespace, declared=False, ok=False, problem=_NO_AUDIENCE.format(ns=namespace)
        )
    out = AudienceCheck(
        namespace=namespace,
        declared=True,
        ok=True,
        containers=len(audience.containers),
        values=len(audience.values),
    )
    if report is not None:
        for table in sorted(t for t in RESTRICTED_ONLY if report.provides(t)):
            column = report.has_column(table, "audience")
            out.tables[table] = _reach_words(
                reach(table, audience.containers, audience.values, audience_column=column)
            )
            if audience.values and not column:
                out.notes.append(f"values match nothing in {table}: it has no audience column")
    if isinstance(present, str):
        # the note concerns a namespace that names containers, or one whose tables are
        # left out because the source did not answer
        if audience.containers or report is None:
            out.notes.append(present)
        return out
    unmatched = sorted(set(audience.containers) - present)
    out.unmatched_count = len(unmatched)
    out.unmatched_containers = unmatched if admin else []
    return out


async def _administered(org: str, entries: Iterable[NamespaceEntry]) -> set[str]:
    """The namespaces of `entries` the caller administers; all of them with auth off.
    It decides what an answer shows and refuses nothing, so a read it could not make is
    not left noted for a later refusal (`fail_closed`)."""
    from server.auth.fail_closed import reset, unreadable

    flagged = {e.namespace: e.restricted for e in entries}
    auth = current_auth()
    if auth is None:
        return set(flagged)
    was = unreadable()
    try:
        return {ns for ns in sorted(flagged) if await _admits(auth, org, ns, flagged=flagged[ns])}
    finally:
        if not was:
            reset()


# How much of a source a caller must administer: inspecting it reads its
# credential, one namespace; rotating, remapping or retiring it changes what
# every namespace of it reads, all of them.
Need = Literal["one", "every"]


def _decides(need: Need, admitted: list[bool]) -> bool:
    return any(admitted) if need == "one" else all(admitted)


async def _authority(org: str, name: str, need: Need) -> tuple[str, DbSource]:
    """The source's key and registry row, once the caller administers what `need` names
    of its namespaces (`_admits`). A source the operator's JSON owns is retired by
    editing the deployment, not from the page; another org's source of the name is
    refused as an unknown one is."""
    from server.auth.fail_closed import note_answered_unverified, reset, unreadable
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(org)
    await registry_sources.refresh_db_sources(force=True)
    key = _key(org, name)
    if sources.source_origin(key) == "config":
        raise ValidationError(
            f"{name!r} comes from the deployment's configuration; change it there and swap",
            code="SOURCE_FROM_CONFIG",
        )
    src = _registered(org, name)
    auth = current_auth()
    if auth is None:
        return key, src  # auth off: dev mode
    subject, _ = current_caller()
    # Names no namespace: the caller may not see them all.
    refusal = f"principal {subject!r} does not administer tracker source {name!r}"
    if not src.namespaces:
        # A row whose namespaces did not parse names none, and nobody
        # administers none (`all([])` would admit it).
        raise AuthInsufficientError(refusal)
    admitted: list[bool] = []
    failed: list[bool] = []
    for ns, spec in sorted(src.namespaces.items()):
        reset()
        admitted.append(await _admits(auth, org, ns, flagged=bool(spec.get("restricted"))))
        failed.append(unreadable())
    if not _decides(need, admitted):
        # The server's refusal only when the reads that failed decided it.
        if _decides(need, [a or f for a, f in zip(admitted, failed, strict=True)]):
            note_answered_unverified()
        # The note where the role wielded would administer what `need` names.
        wielded = [
            a or await authz.wielding_admits_read(auth, Role.ADMIN, org, ns)
            for a, ns in zip(admitted, sorted(src.namespaces), strict=True)
        ]
        noted = _decides(need, wielded)
        raise AuthInsufficientError(authz.unwielded_note(refusal, noted, auth))
    return key, src


def _unopened_refusal(name: str) -> ValidationError:
    """The refusal of a call that would use a source's stored password while no root of
    this process opens it: the call would sign in with none and answer the source's own
    authentication error."""
    return ValidationError(
        f"the password stored for tracker source {quoted_name(name)} does not open with "
        f"{root_names()}; enter the credential again with tracker.source.rotate, or ask the "
        "operator to set the previous root to the one that sealed it and run "
        "`loom secrets reseal`",
        code="CREDENTIAL_REFUSED",
    )


def _stored_password(src: DbSource) -> str:
    """`src`'s stored password, opened, for a probe that connects with it: a probe with
    the empty one fails at the source. SealingUnavailable (503) while it waits for the key
    manager; refuses one that does not open."""
    if src.password_waits:
        raise SealingUnavailable()
    if src.password_unopened:
        raise _unopened_refusal(src.name)
    return src.password


def _registered(org: str, name: str) -> DbSource:
    """The registry row of `name` as last refreshed; refuses a source that is not
    registered."""
    from server.tracker.app import registry_sources

    src = registry_sources.find(org, name)
    if src is None:
        raise ValidationError(f"{name!r} is not a registered tracker source", code="NOT_A_SOURCE")
    return src


async def _read_registry_or_refuse() -> None:
    """Read the registry into the snapshot for a change that holds a source's claim
    (`source_change`) and decides from the rows as stored. A read that failed keeps the
    last snapshot, which can miss a change another process made: the call is refused
    (BackendUnavailableError) before it wrote anything, so any of the ops may be resent."""
    from server.tracker.app import registry_sources

    if not await registry_sources.read_registry():
        raise BackendUnavailableError(
            "the tracker source registry could not be read, so nothing was written; "
            "send the call again",
            operation="qa_sources",
            reason="sources_registry_unread",
            retryable=True,
        )


async def _stored(checked: DbSource) -> DbSource:
    """The registry row of the source `checked`, the row the call read before its checks,
    as the store holds it, for the change that holds the source's claim. A source removed
    since is refused as an unknown one. One removed and registered again since is refused
    (GrantBusyError): the call's checks were made on a registration that is gone. Every
    version of a registration carries its `created_at`, which holds whole seconds, so a
    name registered twice within one second reads as one registration."""
    await _read_registry_or_refuse()
    # No await between the read and the lookup: any request's refresh replaces the snapshot.
    stored = _registered(checked.org, checked.name)
    if stored.created_at != checked.created_at:
        raise GrantBusyError(
            f"tracker source {quoted_name(stored.name)} was registered again while this call "
            "ran; send it again"
        )
    return stored


def _probed(src: DbSource) -> tuple[Any, ...]:
    """What a probe of `src` connects to, signs in with and reads through, as its row
    stores it: the sealed password, never the opened one, and the store it reads."""
    return (
        src.host,
        src.port,
        src.secure,
        src.database,
        src.user,
        src.password_enc,
        src.mapping_json,
        src.store,
        src.store_spec_json,
    )


def _require_as_checked(stored: DbSource, checked: DbSource, *, probed: bool) -> None:
    """Refuse (GrantBusyError) a change of `stored`, the row read under the source's
    claim, when it is not the row the call checked before it: when it names another
    namespace or classifies one otherwise than the caller's authority was decided on
    (`_authority`), or, for a call that `probed` the source, when another change replaced
    its endpoint, credential, mapping or store since, so no credential and mapping are
    stored together that no probe read through, and no switch is decided on a store the
    binding has left. The call sent again checks the row as it is."""
    restricted = {ns: bool(spec.get("restricted")) for ns, spec in stored.namespaces.items()}
    decided = {ns: bool(spec.get("restricted")) for ns, spec in checked.namespaces.items()}
    if restricted != decided or (probed and _probed(stored) != _probed(checked)):
        raise GrantBusyError(
            f"tracker source {quoted_name(stored.name)} changed while this call ran; send it again"
        )


async def _require_admin(auth: AuthInfo, org: str, namespace: str) -> None:
    """Refuse a caller who does not administer `namespace`, a restricted namespace of a
    source (`_admits`). A refusal a failed read made is the server's (`fail_closed`)."""
    from server.auth.fail_closed import refused_unverified, reset

    reset()  # this decision's own reads, not an earlier one's in the request
    if not await _admits(auth, org, namespace, flagged=True):
        refused_unverified()
        subject, _ = current_caller()
        raise AuthInsufficientError(
            f"principal {quoted_name(subject)} does not administer tracker namespace "
            f"{quoted_name(namespace)}"
        )


async def _admits(auth: AuthInfo, org: str, namespace: str, *, flagged: bool) -> bool:
    """Whether the caller administers one namespace of a source: a standard one
    by the gate at admin (a live grant, or a token whose admin role covers it),
    a restricted one by `_administers_restricted`. Restricted when the directory
    says so, as every read decides it, or, while its row is not written yet, when
    the source registered it so (`flagged`), so a missing row does not open it.
    An unreadable classification refuses, noted as the server's."""
    from server.auth.directory import ClassificationUnavailable, directory
    from server.auth.fail_closed import note_unreadable
    from server.identity.app.registration import namespace_row

    try:
        restricted = await directory().is_restricted(org, namespace)
        if flagged and not restricted:
            # The row read here may be newer than the classification snapshot.
            row = await namespace_row(org, namespace)
            restricted = row is None or row.get("classification") == "restricted"
    except ClassificationUnavailable:
        note_unreadable()
        return False
    except Exception as e:  # noqa: BLE001 — an unreadable directory row must refuse
        logger.warning("tracker source: directory row of %s/%s unreadable: %s", org, namespace, e)
        note_unreadable()
        return False
    if not restricted:
        return await authz.row_in_scope(org, namespace, Role.ADMIN, hides_answer=False)
    administers = await _administers_restricted(auth, org, namespace)
    if administers:
        # Decided here and not by the gate, which notes what it admits: a stored answer
        # of the call records this check too.
        authz.note_admitted(auth, org, namespace, Role.ADMIN)
    return administers


async def _administers_restricted(auth: AuthInfo, org: str, namespace: str) -> bool:
    """`authz._check_restricted` at admin, mirrored rule for rule but the naming
    rule; the rules and why: docs/architecture/security.md, Restricted namespaces. A
    delegated token's own role there is `writer` at most (`authz.restricted_own_role`), so
    only a token with no creator administers one: a flat one, or one whose role map holds
    the namespace."""
    from server.auth.delegation import write_ceiling

    if not settings.restricted_serve or auth.org != org:
        return False
    # A trusted caller acting for a subject carries its own claims, not the
    # subject's: it is held to the naming rule the subject's registration lifts.
    if auth.impersonated_by and not authz.names_namespace(auth, org, namespace):
        return False
    own = authz.restricted_own_role(auth, write_ceiling(auth, org, namespace))
    if own is None or own.value < Role.ADMIN.value:
        return False
    return await _holds_admin(org, namespace, subject_in(auth, org))


async def _holds_admin(org: str, namespace: str, subject: str) -> bool:
    grant = await authz.grant_role_for(org, namespace, subject)
    return grant is not None and grant.value >= Role.ADMIN.value


_DB_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


async def handle_tracker_contract(input: TrackerContractInput) -> TrackerContractOutput:
    """The contract before a connection — the tables, their
    columns with what each holds, a blank view per table and each template's
    inputs; with `source`, each template's readiness on that source."""

    _require_same_org(input.org)
    database = str(input.database or "").strip()
    out = record_contract.catalogue(database if _DB_RE.match(database) else "<database>")
    name = str(input.source or "").strip().lower()
    report = await _viewable_report(input.org, name) if name else None
    return TrackerContractOutput(
        **out,
        readiness=template_readiness(report),
        current=[
            CurrentRuleView(table=table, **rule.model_dump(), text=rule_text(table))
            for table, rule in CURRENT.items()
        ],
        version_rule=VERSION_RULE,
    )


async def _viewable_report(org: str, name: str) -> record_contract.ContractReport | None:
    """`name`'s contract report, cached or checked now within the check's budget, for a
    caller who may view one of the namespaces of the source `org` knows by that name;
    None when the source does not answer. Any other caller gets the answer an unknown
    name gets, which confirms no source: another org's source and namespaces of the same
    name grant nothing."""
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    unknown = ValidationError(f"{name!r} is not a configured tracker source", code="NOT_A_SOURCE")
    await registry_sources.refresh_db_sources()
    key = sources.key_for(org, name)
    if key is None:
        raise unknown
    entries = sources.namespace_entries_for(org)
    namespaces = sorted(ns for ns, e in entries.items() if e.source == key)
    ep = sources.endpoint(key)
    viewable = False
    for ns in namespaces:
        if await authz.row_in_scope(org, ns, Role.VIEWER):
            viewable = True
            break
    if ep is None or not viewable:
        raise unknown
    if ep.store == "loom":
        spec = store_loom.parse_spec(ep.store_spec_json)
        return store_loom.report(spec) if spec is not None else None
    rep = contract_reports.cached(key)
    if rep is not None or not sources.credential_configured(key):
        return rep
    try:
        return await asyncio.wait_for(
            contract.check_shared(key, ep.database),
            timeout=settings.tracker_contract_check_budget_s,
        )
    except Exception as e:  # noqa: BLE001 — readiness answers unchecked, not a 500
        degradations.partial("tracker", "contract_unchecked", e)
        logger.info("tracker.contract: contract check of %r did not answer: %s", name, e)
        return None


def id_basis(
    report: record_contract.ContractReport,
) -> tuple[Literal["upstream_id", "source_id"], str]:
    """What a source's item ids follow, and what that means for a moved item: the
    `stable_ids` feature, its `upstream_id` columns present at their types, through the
    source's views or its mapping, and real data in a sampled row."""
    if report.features.get("stable_ids", False):
        return "upstream_id", ""
    held = " (item_aliases present)" if report.provides("item_aliases") else ""
    return "source_id", f"ids follow source_id; moves need item_aliases{held}"


async def dangling_edges(
    key: str, database: str, report: record_contract.ContractReport, *, deadline: float
) -> DanglingEdges:
    """The dangling edges of a bounded sample of the edges of the source keyed `key`,
    added to `loom.tracker.edges_dropped` once per check. A read that fails or runs past
    `deadline` leaves a note."""
    try:
        sample = await asyncio.wait_for(
            source_health.dangling_edge_sample(
                key,
                database,
                report,
                int(settings.tracker_feature_sample_rows),
                max_execution_s=_remaining(deadline),
            ),
            _remaining(deadline),
        )
    except Exception as e:  # noqa: BLE001 — the check reports what it could not read
        return DanglingEdges(note=f"unchecked: {type(e).__name__}")
    for reason, n in sorted(sample.by_reason.items()):
        record_tracker_edges_dropped(reason=reason, n=n)
    logger.info(
        "tracker.source.check: %d of %d sampled edges dangle", sample.dangling, sample.sampled
    )
    return DanglingEdges(
        sampled=sample.sampled, dangling=sample.dangling, by_reason=sample.by_reason
    )


async def handle_tracker_source_check(input: TrackerSourceCheckInput) -> TrackerSourceCheckOutput:
    from server.settings import settings
    from server.tracker.app import registry_sources
    from server.tracker.domain import sources

    _require_same_org(input.org)
    await registry_sources.refresh_db_sources()
    name = str(input.name).strip().lower()
    key = sources.key_for(input.org, name)
    if key is not None and await _read_again_past_an_unopened([key]):
        key = sources.key_for(input.org, name)
    ep = sources.endpoint(key) if key is not None else None
    spec_json = ep.store_spec_json if ep is not None else ""
    # A change another process served is checked as the binding's reads see it: on the
    # store and spec its row names now, and a retired binding is no source
    if key is not None and ep is not None and sources.is_registry_key(key):
        try:
            row, refreshed = await registry_sources.reconciled_store(
                input.org, name, ep.store, store_loom.parse_spec(spec_json)
            )
        except TrackerUnavailable as e:
            raise BackendUnavailableError(
                "the tracker source registry could not be read, so nothing was checked; "
                "send the call again",
                operation="qa_sources",
                reason="sources_registry_unread",
                retryable=True,
            ) from e
        if row is None or not row.active:
            key = ep = None
        else:
            if refreshed:
                key = sources.key_for(input.org, name)
                ep = sources.endpoint(key) if key is not None else None
            spec_json = row.store_spec_json
    entries = [e for e in sources.namespace_entries_for(input.org).values() if e.source == key]
    if ep is not None and ep.store == "loom":
        return await _check_on_loom(
            registry_sources.find(input.org, name), name, store_loom.parse_spec(spec_json), entries
        )
    if key is None or ep is None or not sources.credential_configured(key):
        raise ValidationError(
            f"{name!r} is not a configured tracker source (endpoint or credential missing)",
            code="NOT_A_SOURCE",
        )
    if sources.credential_unopened(key):
        raise _unopened_refusal(name)
    if sources.credential_waits(key):
        raise SealingUnavailable()
    # One deadline for the contract read and every audience check after it
    deadline = time.monotonic() + float(settings.tracker_source_check_timeout_s)
    admin = await _administered(input.org, entries)
    try:
        rep = await asyncio.wait_for(
            contract.check_shared(key, ep.database), timeout=_remaining(deadline)
        )
    except Exception as e:  # noqa: BLE001 — the source did not answer
        # A viewer reads the summary: the error's kind; the driver's text is logged.
        logger.warning("tracker.source.check %s: unreachable: %s: %s", key, type(e).__name__, e)
        return TrackerSourceCheckOutput(
            name=name,
            database=ep.database,
            reachable=False,
            contract={"ok": None, "summary": f"unreachable: {caller_text(e)}"[:300]},
            audiences=await audience_checks(
                key, ep.database, None, entries, admin=admin, deadline=deadline
            ),
            readiness=template_readiness(None),
        )
    basis, note = id_basis(rep)
    checks = audience_checks(key, ep.database, rep, entries, admin=admin, deadline=deadline)
    # the dangling counts describe the source's data: an admin of one of its namespaces
    # reads them, sampled beside the audience checks under the same deadline
    dangling: DanglingEdges | None = None
    if current_auth() is None or admin:
        audiences, dangling = await asyncio.gather(
            checks, dangling_edges(key, ep.database, rep, deadline=deadline)
        )
    else:
        audiences = await checks
    return TrackerSourceCheckOutput(
        name=name,
        database=ep.database,
        reachable=True,
        contract=_contract_shown(rep, name),
        view_templates=record_contract.view_templates(rep),
        audiences=audiences,
        readiness=template_readiness(rep),
        id_basis=basis,
        id_note=note,
        dangling_edges=dangling,
    )


async def _check_on_loom(
    row: DbSource | None,
    name: str,
    spec: store_loom.StoreSpec | None,
    entries: Iterable[NamespaceEntry],
) -> TrackerSourceCheckOutput:
    """`tracker.source.check` of a binding on Loom's store: its report from its stored
    spec and the audience check of each restricted namespace of `entries` against it, with
    no external client and no credential, and its health counted under the caller's reach
    from its registry row (`row`); null when that reach cannot be read."""
    restricted = sorted((e for e in entries if e.restricted), key=lambda e: e.namespace)

    def audiences(rep: record_contract.ContractReport | None) -> list[AudienceCheck]:
        # no container is sampled, so no check lists one an admin alone may read
        return [
            _audience_verdict(rep, e.namespace, e.audience, admin=False, present=_LOOM_UNSAMPLED)
            for e in restricted
        ]

    if spec is None:
        return TrackerSourceCheckOutput(
            name=name,
            contract={"ok": False, "summary": _SPEC_UNPARSED},
            audiences=audiences(None),
            readiness=template_readiness(None),
            store="loom",
        )
    rep = store_loom.report_for(spec, name)
    return TrackerSourceCheckOutput(
        name=name,
        contract=_contract_shown(rep, name),
        audiences=audiences(rep),
        readiness=template_readiness(rep),
        store="loom",
        health=await _health(row, spec) if row is not None else None,
    )


async def _health(row: DbSource, spec: store_loom.StoreSpec) -> StoreHealth | None:
    """The binding's health under the caller's reach; None when that reach cannot be read,
    such as with no signed-in caller where auth is required, and while tracker reads are
    off. A figure that cannot be read is null in it (`loom_reads.health`)."""
    from server.tracker.app import loom_reads

    try:
        return await loom_reads.health(row, spec)
    except Exception as e:  # noqa: BLE001 — the check reports what it could not read
        logger.warning("tracker loom store health failed: %s", type(e).__name__)
        degradations.partial("tracker", "loom_health_unread", e)
        return None


async def handle_tracker_source_rotate(
    input: TrackerSourceRotateInput,
) -> TrackerSourceRotateOutput:
    from datetime import UTC, datetime

    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    key, src = await _authority(input.org, name, "every")
    # A binding on Loom's store that keeps its external database rotates the credential it
    # keeps for switching back: a password changed upstream meanwhile is set before the switch.
    if not src.host:
        raise ValidationError(
            f"{name!r} reads Loom's store and keeps no external database", code="NOT_EXTERNAL"
        )
    _probe, report = await _probe_or_refuse(
        host=src.host,
        port=src.port,
        secure=src.secure,
        database=src.database,
        user=str(input.user),
        password=str(input.password),
        key=key,
        # a mapped source is checked through its own mapping, as add did
        mapping=_parsed_mapping(src.mapping_json) if src.mapping_json else None,
    )
    async with source_change(input.org, name):
        stored = await _stored(src)
        _require_as_checked(stored, src, probed=True)
        # Only the credential changes: the new version row carries every other
        # column (the mapping above all) forward
        await to_its_end_within_claims(
            registry_sources.insert_source(
                dataclasses.replace(stored, user=str(input.user)), password=str(input.password)
            ),
            name=f"tracker.source.rotate {name}",
        )
        await registry_sources.refresh_db_sources(force=True)
        contract_reports.remember(key, report)
    return TrackerSourceRotateOutput(
        name=name,
        contract=_contract_shown(report, name),
        rotated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )


def source_add_audit_subject(input: TrackerSourceAddInput, response: Any) -> dict[str, Any]:
    """What an add's audit row records: the request without the password, with
    the name and host as stored. `loom.audit_log` outlives the source and must
    hold no secret."""
    subject = input.model_dump(mode="json", exclude={"password"})
    subject["name"] = response["name"]
    subject["host"] = response["host"]
    return subject


def source_rotate_audit_subject(input: TrackerSourceRotateInput, response: Any) -> dict[str, Any]:
    """What a rotation's audit row records: which source and the new user, never
    the password."""
    return {"org": input.org, "name": response["name"], "user": input.user}


async def handle_tracker_source_remove(
    input: TrackerSourceRemoveInput,
) -> TrackerSourceRemoveOutput:
    from server.tracker.app import registry_sources

    _require_self_service()
    name = str(input.name).strip().lower()
    if str(input.confirm).strip().lower() != name:
        raise ValidationError(
            f"type the source name ({name}) in `confirm` to retire it", code="CONFIRM_REQUIRED"
        )
    # Retiring deletes every namespace of the source without `namespace.delete`'s
    # own ADMIN gate, so the caller must administer all of them.
    key, src = await _authority(input.org, name, "every")
    landed = False

    async def _retire(row: DbSource) -> None:
        nonlocal landed
        await registry_sources.deactivate_source(row)
        landed = True

    try:
        async with source_change(input.org, name):
            stored = await _stored(src)
            _require_as_checked(stored, src, probed=False)
            await to_its_end_within_claims(_retire(stored), name=f"tracker.source.remove {name}")
    except BackendUnavailableError:
        # The claim's bound can fire while the retired row lands. The source is removed
        # then, and the call sent again would find none: its namespaces are deleted now.
        if not landed:
            raise
    await registry_sources.refresh_db_sources(force=True)
    await _forget_feed(input.org, name)
    retired: list[str] = []
    held: list[str] = []
    for ns in sorted(stored.namespaces):
        try:
            # Each namespace.delete records its own removal.
            with governance_journal.not_journalled("tracker.source.remove"):
                out = await namespace_ops.handle_namespace_delete(
                    NamespaceDeleteInput(org=input.org, namespace=ns)
                )
            if getattr(out, "deleted", False):
                retired.append(ns)
        except LegalHoldError:
            held.append(ns)  # kept with its documents while the hold is active
        except Exception as e:  # noqa: BLE001 — the source is retired either way
            logger.warning(
                "tracker.source.remove: namespace %s/%s not retired: %s", input.org, ns, e
            )
    return TrackerSourceRemoveOutput(
        name=name,
        deactivated=True,
        namespaces_retired=retired,
        namespaces_under_legal_hold=held,
    )


__all__ = [
    "handle_tracker_contract",
    "handle_tracker_source_inspect",
    "handle_tracker_source_set_mapping",
    "handle_tracker_source_add",
    "handle_tracker_source_check",
    "handle_tracker_source_list",
    "handle_tracker_source_remove",
    "handle_tracker_source_rotate",
    "handle_tracker_source_set_audience",
    "audience_check",
    "audience_checks",
    "record_feed_run",
    "source_add_audit_subject",
    "source_rotate_audit_subject",
]
