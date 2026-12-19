"""The speaker erasure's saga: one person's turns removed from the meetings and chats of
some namespaces, the titles that name them neutralized, older versions purged, the
decisions that quote them deleted, and an entry per namespace that keeps the person's
words out of every later discussion write (docs/architecture/speaker-erasure.md).

Steps, in order: `speaker.suppress` (entries first, closing the race with a sync),
`speaker.decisions` (quotes are matched on the person's turn text, so before the rewrite),
`speaker.rewrite`, `speaker.receipts` (the read receipts and ledger rows that name the
person by an identifier that is no Loom user id), `speaker.purge_versions`, then
`verify.residue`. Each step is idempotent per page. The decisions and rewrite steps record
what they are about to change in `loom.speaker_erasure_items` before the write, and the
purge acts on what they recorded; the receipts step records nothing and finds its rows
again on each run. A legal hold wins: a held document is listed, left, and erased by the
release runner registered at the end of this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from server.auth import aliases, authz
from server.auth.jwt import AuthInfo
from server.core import leases, pg
from server.core.background import bounded_gather
from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.naming import RESERVED_REFUSED, is_reserved_name
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import hold_waits, speaker_entries
from server.erasure.app.speaker_authz import across_namespaces, admits_org_wide, org_wide_view
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash, text_names_person
from server.erasure.domain.scopes import (
    MAX_SELECTED_DOCUMENTS,
    DecisionReach,
    SpeakerScope,
    SpeakerScopeTooLarge,
    hash_speaker_scope,
    parse_speaker_scope,
    speaker_summary_of,
)
from server.erasure.domain.speaker_match import (
    ClearPerson,
    DocMatch,
    HashedPerson,
    SuppressionEntry,
    match_turn_map,
)
from server.erasure.domain.step_claims import StepClaimBusy, step_holder
from server.erasure.store import pg_ledger, steps_ledgers, steps_memory
from server.erasure.store import speaker_suppressions as entries_store
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store.rows import RequestRow
from server.erasure.store.speaker_items import (
    SpeakerItems,
    decision_item,
    insert_items,
    key_of,
    key_text,
    read_items,
)
from server.knowledge.app import (
    document_state,
    legal_holds,
    removal_requests,
    source_claims,
    source_rules,
    speaker_documents,
    suppression,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.speaker_documents import LoadedDoc, OwedHeadsTooMany, Rewritten
from server.knowledge.domain import speaker_text
from server.knowledge.domain.discussion import (
    DiscussionItem,
    ItemMeta,
    Turn,
    discussion_kind,
    normalize_name,
)
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import TURN_LEASE_TTL_S
from server.memory.app import speaker_decisions
from server.memory.domain.lineage import MemoryKey
from server.observability import audit, degradations
from server.operations.base import Role
from server.settings import KEEP_OUT_MAX_SETTING, settings
from server.workers import pass_context

log = logging.getLogger(__name__)

PAGE = 20  # not a setting: documents held in memory at once
REWRITE_CONCURRENCY = 4  # not a setting: rewrites of one page at once
MAX_DECISION_KEYS = 20_000  # not a setting: decisions one erasure purges
MAX_REMOVED_KEYS = 2_000  # not a setting: removed-turn hashes one document item keeps
PENDING_SCAN = 2_000  # not a setting: unmapped heads a name-only count reads per namespace
TURN_WAIT_POLL_S = 0.5  # not a setting: the wait between two reads of the running turns
# Bounds an upload's publish that read the entries before they existed: it writes within
# its source claim.
SETTLE_S = 2 * source_claims.SOURCE_CLAIM_S
CLAIM_TTL_S = 60.0  # not a setting: the takeover wait of a claim renewed every 10 s
CLAIM_WAIT_S = 10.0  # not a setting: the wait for another run's claim before leaving it the row
HEARTBEAT_S = 120.0  # not a setting: two beats fit in recovery's 300 s stale threshold
# The budget of a run with no write deadline.
SPEAKER_RUN_S = 600.0  # not a setting: recovery's MAX_PASS_SECONDS is sized to fit it
SPEAKER_STEP_NAMES = (
    "speaker.suppress",
    "speaker.decisions",
    "speaker.rewrite",
    "speaker.receipts",
    "speaker.purge_versions",
)
# The steps with Postgres writes, each marked in the Postgres ledger once they commit.
SPEAKER_PG_STEPS = frozenset({"speaker.decisions", "speaker.rewrite", "speaker.purge_versions"})
_SLACK_ITEMS = ("slack_thread", "slack_channel_day")
_TRAILING_UTC = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC$")
_COUNT_KEYS = (
    "documents_rewritten",
    "turns_removed",
    "titles_rewritten",
    "titles_kept",
    "decisions_purged",
    "decisions_outside_scope",
    "found_after_preview",
    "name_only_not_erased",
    "deleted_documents_purged",
)


def turn_wait_max_s() -> float:
    """How long a step waits for sync turns that read the entries before they existed:
    the longest a sync pass runs, plus a lapsed lease's TTL. Read per call."""
    return float(settings.knowledge_source_sync_max_pass_seconds) + TURN_LEASE_TTL_S


class SpeakerRunBusy(StepClaimBusy):
    """Another run of this speaker saga holds its claim."""


def _full_text(namespace: str, cap: int) -> str:
    """Why a namespace takes no more keep-out entry, and the two ways to make room."""
    return (
        f"{namespace} already keeps the words of {cap:,} erased people out of later syncs "
        f"({KEEP_OUT_MAX_SETTING}); remove entries no longer needed, or have a platform "
        f"admin raise {KEEP_OUT_MAX_SETTING}, then erase again."
    )


class SuppressionsFull(Exception):
    def __init__(self, namespace: str, cap: int) -> None:
        super().__init__(_full_text(namespace, cap))


class SpeakerPurgeIncomplete(Exception):
    """A purge left documents for a later try (the purge back-pressure)."""


class SpeakerDeliveriesOwed(Exception):
    """More documents of a namespace wait for delivery to ClickHouse than one read lists."""


# ============================================================
# The run
# ============================================================


def _fresh_detail() -> dict[str, Any]:
    return {"v": 1, "counts": dict.fromkeys(_COUNT_KEYS, 0)}


def _iso_now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(timespec="milliseconds")


def _parse_iso(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def _no_save() -> None:
    return None


@dataclass
class SpeakerRun:
    org: str
    erasure_id: str
    scope: SpeakerScope  # stored form
    person: HashedPerson
    detail: dict[str, Any]
    items: SpeakerItems
    requested_at: datetime
    actor: str
    reference: str
    replay: bool = False
    save: Callable[[], Awaitable[None]] = _no_save
    on_progress: Callable[[], None] = lambda: None
    namespaces: tuple[str, ...] = field(default=())
    # Each address's `aliases.held_by_loom_principal` answer, read once per run: the step
    # and the census share it. Kept in memory only, as the scope stores hashes.
    principals: dict[str, bool] = field(default_factory=dict)

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = self.detail.setdefault("counts", dict.fromkeys(_COUNT_KEYS, 0))
        return counts

    async def record(self, rows: Sequence[tuple[str, str, str, str]]) -> None:
        """Write `rows` ahead of the writes they guard, in both stores."""
        if not rows:
            return
        await insert_items(self.org, self.erasure_id, self.requested_at, rows)
        self.items = self.items.with_rows(rows)
        self.on_progress()


async def start_run(
    org: str,
    erasure_id: str,
    scope_value: str,
    row: Mapping[str, Any],
    *,
    replay: bool = False,
    on_progress: Callable[[], None] = lambda: None,
) -> SpeakerRun:
    """The run of a stored speaker scope: its person, its detail from the ledger row, and
    the items both stores hold."""
    scope = parse_speaker_scope(scope_value)
    try:
        detail = json.loads(str(row.get("detail") or "")) if row.get("detail") else {}
    except json.JSONDecodeError:
        detail = {}
    if not isinstance(detail, dict) or not detail:
        detail = _fresh_detail()
    requested_at = row["requested_at"]
    from server.erasure.app import saga  # it imports this module

    return SpeakerRun(
        org=org,
        erasure_id=erasure_id,
        scope=scope,
        person=HashedPerson.of_scope(org, scope),
        detail=detail,
        items=await read_items(org, erasure_id, requested_at),
        requested_at=requested_at,
        actor=saga.audit_actor(row),
        reference=str(row.get("reference") or ""),
        replay=replay,
        on_progress=on_progress,
        namespaces=scope.namespaces,
    )


@asynccontextmanager
async def saga_claim(org: str, erasure_id: str) -> AsyncIterator[None]:
    """One run of the saga at a time, from before its items are read through its census:
    another run's claim raises SpeakerRunBusy inside the step error, which leaves the row
    to that run."""
    from server.erasure.app.saga_steps import ErasureStepError

    name = f"erasure_speaker/{org}/{erasure_id}"
    holder = step_holder(erasure_id, leases.default_holder())
    try:
        async with leases.cluster_lease(
            name, ttl_s=CLAIM_TTL_S, wait_s=CLAIM_WAIT_S, holder=holder
        ):
            yield
    except leases.LeaseBusy as e:
        busy = SpeakerRunBusy(
            "another run of this speaker erasure is working", holder=e.holder, saga=erasure_id
        )
        raise ErasureStepError("speaker.claim", busy) from e
    except leases.LeaseUnavailable as e:
        raise ErasureStepError("speaker.claim", e) from e


@asynccontextmanager
async def beating(save: Callable[[], Awaitable[None]]) -> AsyncIterator[None]:
    """A checkpoint at once and every HEARTBEAT_S while the block runs, so a step that
    outlives the stale threshold is not taken for a dead run."""

    async def beat() -> None:
        while True:
            try:
                await save()
            except Exception as e:  # noqa: BLE001 — a missed beat leaves the row to the claim
                log.warning("speaker erasure: heartbeat not written: %s", type(e).__name__)
            await asyncio.sleep(HEARTBEAT_S)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ============================================================
# Preparation (erasure.request)
# ============================================================


def _needs_admin(ns: str) -> AuthInsufficientError:
    return AuthInsufficientError(f"Previewing an erasure needs admin on {quoted_name(ns)}.")


async def authorize(input: ErasureRequestInput, auth: AuthInfo | None) -> DecisionReach:
    """Who may erase this scope: admin on its one namespace, or an org admin for several;
    an org admin admitted by the org-wide view alone never names a restricted namespace
    hidden from it or a collection it may not read. The reach of the decisions the saga
    purges: the org for an org-wide admin, else the scope's namespaces."""
    scope = parse_speaker_scope(input.scope_value)
    org, named = input.org, sorted(scope.namespaces)
    if any(is_reserved_name(ns) for ns in named):
        raise AuthInsufficientError(f"{RESERVED_REFUSED}: no speaker erasure names one")
    if auth is None:
        return "org"
    view_needed = False
    if len(named) > 1:
        if not authz.org_wide_admin(auth, org):
            raise AuthInsufficientError(across_namespaces(org))
        view_needed = True
    elif not await authz.row_in_scope(org, named[0], Role.ADMIN):
        if not authz.org_wide_admin(auth, org):
            raise _needs_admin(named[0])
        view_needed = True
    if view_needed:
        view = await org_wide_view(auth, org, erasing=True)
        for ns in named:
            if view is None or not admits_org_wide(ns, view):
                raise _needs_admin(ns)
    return "org" if authz.org_wide_admin(auth, org) else "scope"


def _stored_requester(org: str, requester: str, scope: SpeakerScope) -> str:
    """The requester as stored: the person's own email or Slack id stored as its hash."""
    for kind, values in (("email", scope.emails), ("slack_id", scope.slack_user_ids)):
        try:
            mine = person_hash(org, kind, requester)  # type: ignore[arg-type]
        except ValueError:
            continue
        if any(person_hash(org, kind, v) == mine for v in values):  # type: ignore[arg-type]
            return f"person:{mine}"
    return requester


async def prepare(
    input: ErasureRequestInput,
    *,
    decisions_reach: DecisionReach,
    report: tuple[str, str] = ("", ""),
) -> ErasureRequestInput:
    """The request with its scope checked against the preview and stored hashed: the
    preview's hash must be this selection's and these turns', each selected document must
    still hold the person's turns the preview showed, and no namespace may already keep
    `erasure_keep_out_max_entries` people out. `report`: the (namespace, report id) of the
    removal request the erasure answers, kept in the stored scope."""
    scope = parse_speaker_scope(input.scope_value)
    if scope.hashed:
        raise ValidationError("send the scope erasure.speaker_preview took, not a stored one")
    if sm.preview_sha256(scope.selection, scope.preview_turns) != input.preview_sha256:
        raise ValidationError(
            "preview_sha256 is not the hash of this selection and these preview turns; "
            "preview again",
            reason="preview_mismatch",
        )
    cap = settings.erasure_keep_out_max_entries
    for ns in scope.namespaces:
        if await speaker_entries.active_count(input.org, ns) >= cap:
            raise PreconditionFailedError(
                _full_text(ns, cap),
                reason="suppressions_full",
                namespace=ns,
                setting=KEEP_OUT_MAX_SETTING,
            )
    person = ClearPerson.of(scope.emails, scope.slack_user_ids, scope.speaker_names)
    narrowed: dict[str, dict[str, tuple[str, ...]]] = {}
    stale: list[dict[str, str]] = []
    for ns in scope.namespaces:
        narrowed[ns], gone = await _narrowed(input.org, ns, scope, person)
        stale += [{"namespace": ns, "source_uri": u} for u in gone]
    if stale:
        raise PreconditionFailedError(
            "This person's words in a selected document changed since the preview. Preview "
            "again; your choices are kept.",
            reason="preview_stale",
            documents=stale,
        )
    return input.model_copy(
        update={
            "scope_value": hash_speaker_scope(
                input.org,
                scope,
                preview_sha256=input.preview_sha256,
                narrowed=narrowed,
                decisions_reach=decisions_reach,
                report=report,
            ),
            "requester": _stored_requester(input.org, input.requester, scope),
            "preview_sha256": "",
        }
    )


async def _narrowed(
    org: str, ns: str, scope: SpeakerScope, person: ClearPerson
) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """(the documents of `ns` the admin narrowed: deselected, or with a name deselected;
    the selected ones whose preview turns are no longer the person's)."""
    selection = scope.selection.get(ns, {})
    out: dict[str, tuple[str, ...]] = {uri: () for uri, labels in selection.items() if not labels}
    chosen = [uri for uri, labels in selection.items() if labels]
    stale: list[str] = []
    for i in range(0, len(chosen), PAGE):
        page = chosen[i : i + PAGE]
        loaded = await speaker_documents.load_current(org, ns, page)
        missing = [u for u in page if u not in loaded]
        loaded.update(await speaker_documents.load_deleted(org, ns, missing))
        for uri in page:
            want = set(scope.preview_turns.get(ns, {}).get(uri, ()))
            d = loaded.get(uri)
            if d is None:
                if want:
                    stale.append(uri)
                continue
            labels = selection[uri]
            keys = frozenset(person.selection_key(x) for x in labels)
            m_sel = match_turn_map(person, d.turn_map, d.text, selected=keys)
            if not want <= set(m_sel.turn_hashes):
                stale.append(uri)
                continue
            m_all = match_turn_map(person, d.turn_map, d.text, selected=None)
            if (m_sel.turn_ids, m_sel.participants) != (m_all.turn_ids, m_all.participants):
                out[uri] = tuple(labels)
    return out, stale


def request_audit_subject(input: ErasureRequestInput, response: Any) -> dict[str, Any]:
    """What `erasure.request`'s audit row records: for a speaker scope its summary and the
    person's hashes, never a clear identifier; for another its subject and reference."""
    if input.scope_type != "speaker":
        return {**audit.input_subject(input), "reference": input.reference}
    try:
        scope = parse_speaker_scope(input.scope_value)
    except ValueError:
        return {"scope_type": "speaker", "scope": "{}", "reference": input.reference}
    # Distinct hashes, so the counts are the stored scope's: "Ana@acme.com" and
    # "ana@acme.com" are one email.
    emails = {person_hash(input.org, "email", e) for e in scope.emails}
    slack_ids = {person_hash(input.org, "slack_id", x) for x in scope.slack_user_ids}
    names = {person_hash(input.org, "name", n) for n in scope.speaker_names}
    return {
        "scope_type": "speaker",
        "scope": speaker_summary_of(scope.namespaces, len(emails), len(slack_ids), len(names)),
        "person_sha256": sorted(emails | slack_ids),
        "reference": input.reference,
        "requester": _stored_requester(input.org, input.requester, scope),
        "preview_sha256": input.preview_sha256,
    }


# ============================================================
# speaker.suppress
# ============================================================


def _identifier_counts(scope: SpeakerScope) -> dict[str, int]:
    return {
        "emails": len(scope.emails),
        "slack_user_ids": len(scope.slack_user_ids),
        "speaker_names": len(scope.speaker_names),
    }


def _titles_of(scope: SpeakerScope, ns: str, choice: str) -> set[str]:
    return {address_sha256(u) for u, c in scope.titles.get(ns, {}).items() if c == choice}


async def step_suppress(run: SpeakerRun) -> int:
    """An entry per namespace (written again by a resume, never revived once removed),
    then a wait for the sync turns that read the entries before they existed."""
    written = 0
    for ns in run.scope.namespaces:
        entry_id = speaker_entries.entry_id_of(run.erasure_id, ns)
        if await entries_store.entry(run.org, ns, entry_id) is not None:
            continue
        cap = settings.erasure_keep_out_max_entries
        if await entries_store.active_count(run.org, ns) >= cap:
            raise SuppressionsFull(ns, cap)
        await entries_store.insert_entry(
            run.org,
            ns,
            entry_id=entry_id,
            erasure_id=run.erasure_id,
            reference=run.reference,
            emails=run.person.emails,
            slack_ids=run.person.slack_ids,
            names=run.person.names,
            title_tokens=run.person.title_tokens,
            retitled=_titles_of(run.scope, ns, "retitle"),
            kept_titles=_titles_of(run.scope, ns, "keep"),
            selected={
                address_sha256(u): tuple(h) for u, h in run.scope.narrowed.get(ns, {}).items()
            },
            decision_reach=("*",) if run.scope.decisions_reach == "org" else run.scope.namespaces,
            include_naming_decisions=run.scope.include_naming_decisions,
            retitle_later=run.scope.retitle_later,
            counts=_identifier_counts(run.scope),
        )
        written += 1
    if "suppressed_at" not in run.detail:
        run.detail["suppressed_at"] = _iso_now()
        await run.save()
    await _wait_for_turns(run)
    return written


async def _wait_for_turns(run: SpeakerRun) -> None:
    running = await speaker_documents.running_turns(run.org, run.scope.namespaces)
    await speaker_documents.wait_turns_end(
        running, deadline=time.monotonic() + turn_wait_max_s(), poll_s=TURN_WAIT_POLL_S
    )


# ============================================================
# Candidates
# ============================================================


def _pages(uris: Sequence[str]) -> list[list[str]]:
    return [list(uris[i : i + PAGE]) for i in range(0, len(uris), PAGE)]


async def _owed(run: SpeakerRun, ns: str) -> list[speaker_documents.OwedHead]:
    try:
        return await speaker_documents.owed_heads(run.org, ns)
    except OwedHeadsTooMany as e:
        raise SpeakerDeliveriesOwed(
            f"more than {speaker_documents.MAX_OWED_HEADS:,} documents of {ns} wait for "
            "delivery to ClickHouse"
        ) from e


async def candidates_all(run: SpeakerRun, *, deleted: bool = False) -> dict[str, list[str]]:
    """Per namespace, the documents a step loads: the selected ones, and those whose map
    names the person by email or Slack id beyond the selection (S6 and the heads ClickHouse
    is still owed), a document the selection names but deselected left out."""
    out: dict[str, list[str]] = {}
    extra_total = 0
    for ns in run.scope.namespaces:
        sel_ns = run.scope.selection.get(ns, {})
        hits = await speaker_documents.matching_by_hash(
            run.org,
            ns,
            run.person,
            name_only=False,
            deleted=deleted,
            limit=len(sel_ns) + MAX_SELECTED_DOCUMENTS + 1,
        )
        owed = [
            h.source_uri
            for h in await _owed(run, ns)
            if h.deleted == deleted and sm.key_basis(run.person, h.keys) in ("email", "slack_id")
        ]
        extra = sorted({*hits, *owed} - set(sel_ns))
        extra_total += len(extra)
        if extra_total > MAX_SELECTED_DOCUMENTS:
            raise SpeakerScopeTooLarge(
                f"more than {MAX_SELECTED_DOCUMENTS:,} documents match since the preview; "
                "preview again and erase fewer namespaces at a time"
            )
        out[ns] = sorted({*(u for u, labels in sel_ns.items() if labels), *extra})
    return out


async def name_only_count(run: SpeakerRun, ns: str) -> int:
    """The documents of `ns` outside the selection that name the person by a name alone:
    another person may share it, so they are counted, never erased."""
    sel_ns = set(run.scope.selection.get(ns, {}))
    found: set[str] = set()
    for deleted in (False, True):
        found.update(
            await speaker_documents.matching_by_hash(
                run.org,
                ns,
                run.person,
                name_only=True,
                deleted=deleted,
                limit=MAX_SELECTED_DOCUMENTS + 1,
            )
        )
    found.update(
        h.source_uri
        for h in await _owed(run, ns)
        if sm.key_basis(run.person, h.keys) == "name_only"
    )
    if run.person.names and len(found - sel_ns) < MAX_SELECTED_DOCUMENTS:
        pending = await speaker_documents.pending_uris(run.org, ns, limit=PENDING_SCAN)
        for deleted in (False, True):
            uris = [p.source_uri for p in pending if p.deleted == deleted]
            uris = [u for u in uris if u not in sel_ns and u not in found]
            for page in _pages(uris):
                load = speaker_documents.load_deleted if deleted else speaker_documents.load_current
                for uri, d in (await load(run.org, ns, page)).items():
                    m = match_turn_map(run.person, d.turn_map, d.text, selected=None)
                    if m.basis == "name_only":
                        found.add(uri)
    return min(len(found - sel_ns), MAX_SELECTED_DOCUMENTS)


# ============================================================
# Plans
# ============================================================


@dataclass(frozen=True, slots=True)
class Plan:
    m: DocMatch
    retitle_at: datetime | None
    title_kept: bool  # names the person and stays
    new: bool  # found after the preview

    def writes(self) -> bool:
        return bool(self.m.turn_ids or self.m.participants or self.retitle_at is not None)

    def value(self, d: LoadedDoc) -> str:
        return json.dumps(
            {
                "rev": d.row.revision,
                "turns": len(self.m.turn_ids),
                "participants": len(self.m.participants),
                "retitled": self.retitle_at is not None,
                "new": self.new,
                "removed": list(
                    sm.removed_turn_keys(d.turn_map, d.text, self.m.turn_ids)[:MAX_REMOVED_KEYS]
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )


def retitling(scope: SpeakerScope) -> bool:
    return scope.retitle_later or any(
        c == "retitle" for docs in scope.titles.values() for c in docs.values()
    )


def _retitle(run: SpeakerRun, ns: str, uri: str, d: LoadedDoc) -> tuple[datetime | None, bool]:
    """(the time a neutral title shows, or None; whether a title that names the person
    stays)."""
    if d.item_type in _SLACK_ITEMS or d.turn_map.kind == "chat":
        return None, False
    if text_names_person(f"{d.row.title} {d.turn_map.topic}", run.person.needles) is None:
        return None, False
    choice = run.scope.titles.get(ns, {}).get(uri)
    if choice == "retitle" or (choice is None and run.scope.retitle_later):
        return speaker_text.neutral_title_time(d.turn_map, d.row.ingested_at), False
    return None, True


def plan_document(run: SpeakerRun, ns: str, d: LoadedDoc) -> Plan | None:
    """What the saga changes in one loaded document; None for a document found after the
    preview whose only match is a name (another person may share it)."""
    selection = run.scope.selection.get(ns, {})
    new = d.source_uri not in selection
    selected = None if new else frozenset(selection[d.source_uri])
    m = match_turn_map(run.person, d.turn_map, d.text, selected=selected)
    if new and m.basis == "name_only":
        return None
    retitle_at, kept = _retitle(run, ns, d.source_uri, d)
    return Plan(m=m, retitle_at=retitle_at, title_kept=kept, new=new)


# ============================================================
# speaker.decisions
# ============================================================


def in_reach(scope: SpeakerScope, key: MemoryKey) -> bool:
    return scope.decisions_reach == "org" or key[0] in scope.namespaces


async def _drop_answer_caches(org: str, namespaces: Collection[str]) -> None:
    """The cached answers that may quote the purged decisions, of every namespace named."""
    names = sorted(set(namespaces))
    if not names:
        return
    await graph_steps.delete_llm_response_cache_by_namespace(org, names)
    await graph_steps.delete_ask_precedents_by_namespace(org, names)
    await graph_steps.delete_code_answers_by_namespace(org, names)
    from server.core import namespace_write_marks

    for ns in names:
        await namespace_write_marks.bump(org, ns, "erasure")


async def _found_for_page(
    run: SpeakerRun, ns: str, loaded: Mapping[str, LoadedDoc]
) -> list[speaker_decisions.FoundDecision]:
    runs: dict[str, set[tuple[str, ...]]] = {}
    labels: dict[str, frozenset[str]] = {}
    turn_ids: dict[str, tuple[int, frozenset[int]]] = {}
    for d in loaded.values():
        p = plan_document(run, ns, d)
        # A decision quotes a turn: a document where the person only attends has none,
        # and `speaker.rewrite` takes them off its participants.
        if p is None or not p.m.turn_ids:
            continue
        _matched(runs, labels, turn_ids, d, p.m)
    if not runs:
        return []
    return await speaker_decisions.find_decisions(
        run.org,
        ns,
        runs,
        person_labels=labels,
        person_turn_ids=turn_ids,
        needles=run.person.needles,
        include_naming=run.scope.include_naming_decisions,
    )


def _matched(
    runs: dict[str, set[tuple[str, ...]]],
    labels: dict[str, frozenset[str]],
    turn_ids: dict[str, tuple[int, frozenset[int]]],
    d: LoadedDoc,
    m: DocMatch,
) -> None:
    mine = set(m.turn_ids)
    bodies = [sm.turn_body(d.text, t) for t in d.turn_map.turns if t.turn_id in mine]
    runs[d.source_uri] = sm.quote_runs(bodies)
    labels[d.source_uri] = frozenset(normalize_name(x) for x in m.labels)
    turn_ids[d.source_uri] = (d.row.revision, frozenset(m.turn_ids))


def _wanted(f: speaker_decisions.FoundDecision, include_naming: bool) -> bool:
    return f.quoting or (include_naming and f.naming)


def _revisions(items: SpeakerItems, ns: str) -> dict[str, int]:
    return {u: int(v.get("rev") or 0) for u, v in items.documents.get(ns, {}).items()}


def _since(run: SpeakerRun) -> datetime:
    return _parse_iso(run.detail.get("decisions_started_at")) or run.requested_at


async def step_decisions(run: SpeakerRun) -> int:
    """Every in-reach decision that quotes the person (names them too, when asked),
    recorded, then purged with every version and copy; the cached answers that may quote
    them dropped. Under replay only the recorded keys go: a recompute cannot see purged
    rows."""
    if "decisions_started_at" not in run.detail:
        # On the clock that stamps an edge's `changed_at`, to its millisecond: an edge
        # written before the step never reads as a late extraction, whose key goes.
        started = await speaker_decisions.edge_clock()
        run.detail["decisions_started_at"] = started.isoformat(timespec="milliseconds")
        await run.save()
    keys: set[MemoryKey] = set(run.items.decisions)
    outside: set[MemoryKey] = set()
    if not run.replay:
        live = await candidates_all(run)
        gone = await candidates_all(run, deleted=True)
        for ns in run.scope.namespaces:
            for deleted, uris in ((False, live.get(ns, [])), (True, gone.get(ns, []))):
                load = speaker_documents.load_deleted if deleted else speaker_documents.load_current
                for page in _pages(uris):
                    for f in await _found_for_page(run, ns, await load(run.org, ns, page)):
                        if _wanted(f, run.scope.include_naming_decisions):
                            (keys if in_reach(run.scope, f.key) else outside).add(f.key)
            late = await speaker_decisions.late_edges(
                run.org, ns, _revisions(run.items, ns), _since(run)
            )
            keys.update(k for k in late if in_reach(run.scope, k))
            if len(keys) > MAX_DECISION_KEYS:
                raise SpeakerScopeTooLarge(
                    "too many quoting decisions for one erasure; narrow the namespaces"
                )
        new = sorted(keys - set(run.items.decisions))
        await run.record([decision_item(k) for k in new])
    ordered = sorted(keys)
    left = await speaker_decisions.purge(run.org, ordered, erasure_id=run.erasure_id)
    await _drop_answer_caches(run.org, {*run.scope.namespaces, *(k[0] for k in ordered)})
    if left:
        # Still unconfirmed after the purge's own wait (a busy fence, a content send in
        # flight, a mutation backlog): the step is not done while a recorded key holds
        # rows, and its next run purges the recorded keys again by key.
        raise SpeakerPurgeIncomplete(f"{len(left)} decisions wait for a purge to finish")
    if not run.replay:
        run.counts["decisions_purged"] = len(keys)
        run.counts["decisions_outside_scope"] = len(outside - keys)
    await run.save()
    await _mark_pg_step(run, "speaker.decisions")
    return len(keys)


# ============================================================
# speaker.rewrite
# ============================================================


async def _hold_waits(
    run: SpeakerRun,
    ns: str,
    held: Mapping[str, tuple[int, ...]],
    turns: Mapping[str, int],
    source_names: Mapping[str, str] | None = None,
) -> None:
    if not held:
        return
    await run.record([("held", ns, u, "") for u in sorted(held)])
    await hold_waits.record_waits(
        run.org,
        ns,
        run.erasure_id,
        "speaker",
        dict(held),
        reference=run.reference,
        suppression_entry=speaker_entries.entry_id_of(run.erasure_id, ns),
        turns=dict(turns),
        source_names=dict(source_names or {}),
        reopen_done=True,
    )


async def step_rewrite(run: SpeakerRun) -> int:
    """Each found document rewritten without the person's turns, participants and the
    titles that name them (held ones listed and left), deleted ones removed for good, the
    `document` rule notes that name them retitled."""
    found = await candidates_all(run)
    gone = await candidates_all(run, deleted=True)
    written = 0
    for ns in run.scope.namespaces:
        held = await legal_holds.held_set(run.org, ns)
        for page in _pages(found.get(ns, [])):
            written += await _rewrite_page(run, ns, page, held)
        await _remove_deleted(run, ns, gone.get(ns, []), held)
        await _retitle_notes(run, ns)
    names = 0
    for ns in run.scope.namespaces:
        names += await name_only_count(run, ns)
    run.counts["name_only_not_erased"] = min(names, MAX_SELECTED_DOCUMENTS)
    await run.save()
    await _mark_pg_step(run, "speaker.rewrite")
    return written


async def _rewrite_page(run: SpeakerRun, ns: str, page: Sequence[str], held: HeldSet) -> int:
    loaded = await speaker_documents.load_current(run.org, ns, page)
    held_docs = await legal_holds.held_documents(run.org, ns, list(loaded), held=held)
    titles: list[tuple[str, str, str, str]] = []
    waits: dict[str, tuple[int, ...]] = {}
    wait_turns: dict[str, int] = {}
    plans: list[tuple[LoadedDoc, Plan]] = []
    kept = run.items.titles_kept.get(ns, frozenset())
    for uri, d in loaded.items():
        p = plan_document(run, ns, d)
        if p is None:
            continue
        if p.title_kept and uri not in kept:
            titles.append(("title_kept", ns, uri, ""))
        if not p.writes():
            continue
        if hold_ids := held_docs.get(uri, ()):
            waits[uri] = hold_ids
            wait_turns[uri] = len(p.m.turn_ids)
            continue
        plans.append((d, p))
    await run.record(titles)
    await _hold_waits(run, ns, waits, wait_turns, {u: loaded[u].source_name for u in waits})
    await _late_quoting(run, ns, plans)
    await run.record([("document", ns, d.source_uri, p.value(d)) for d, p in plans])
    results = await bounded_gather(
        REWRITE_CONCURRENCY, [_rewrite_retrying(run, ns, d, p) for d, p in plans]
    )
    return sum(1 for r in results if r.written)


async def _rewrite_retrying(run: SpeakerRun, ns: str, d: LoadedDoc, p: Plan) -> Rewritten:
    """The rewrite, and once more over a fresh head when the head moved since the load."""
    r = await speaker_documents.rewrite_document(
        run.org, ns, d, p.m, p.retitle_at, erasure_id=run.erasure_id, actor=run.actor
    )
    if not r.conflict:
        return r
    fresh = (await speaker_documents.load_current(run.org, ns, [d.source_uri])).get(d.source_uri)
    if fresh is None:
        return r
    again = plan_document(run, ns, fresh)
    if again is None or not again.writes():
        return Rewritten(False, False, fresh.row.revision, 0, 0, False)
    await run.record([("document", ns, fresh.source_uri, again.value(fresh))])
    r = await speaker_documents.rewrite_document(
        run.org, ns, fresh, again.m, again.retitle_at, erasure_id=run.erasure_id, actor=run.actor
    )
    return Rewritten(False, True, r.revision, 0, 0, False) if r.conflict else r


async def _late_quoting(run: SpeakerRun, ns: str, plans: Sequence[tuple[LoadedDoc, Plan]]) -> None:
    """The decisions mined from the planned documents' current text since
    `speaker.decisions` ran: recorded and purged before the rewrites take source claims."""
    runs: dict[str, set[tuple[str, ...]]] = {}
    labels: dict[str, frozenset[str]] = {}
    turn_ids: dict[str, tuple[int, frozenset[int]]] = {}
    for d, p in plans:
        if p.m.turn_ids:
            _matched(runs, labels, turn_ids, d, p.m)
    if not runs:
        return
    found = await speaker_decisions.find_decisions(
        run.org,
        ns,
        runs,
        person_labels=labels,
        person_turn_ids=turn_ids,
        needles=run.person.needles,
        include_naming=run.scope.include_naming_decisions,
    )
    known = set(run.items.decisions)
    late = sorted(
        {
            f.key
            for f in found
            if _wanted(f, run.scope.include_naming_decisions)
            and in_reach(run.scope, f.key)
            and f.key not in known
        }
    )
    if not late:
        return
    await run.record([decision_item(k) for k in late])
    # A key left unconfirmed is recorded: the census counts its rows and reopens
    # `speaker.decisions`, which purges it again.
    await speaker_decisions.purge(run.org, late, erasure_id=run.erasure_id)
    await _drop_answer_caches(run.org, {ns, *(k[0] for k in late)})


async def _remove_deleted(run: SpeakerRun, ns: str, uris: Sequence[str], held: HeldSet) -> int:
    """Each deleted document holding the person's turns: a privacy removal record, so no
    restore brings it back (`speaker.purge_versions` purges it whole). Never rewritten: a
    new live revision would undelete it."""
    removed = 0
    for page in _pages(uris):
        loaded = await speaker_documents.load_deleted(run.org, ns, page)
        plans = {u: p for u, d in loaded.items() if (p := plan_document(run, ns, d)) and p.writes()}
        if not plans:
            continue
        held_docs = await legal_holds.held_documents(run.org, ns, sorted(plans), held=held)
        waits = {u: held_docs[u] for u in plans if held_docs.get(u)}
        await _hold_waits(
            run,
            ns,
            waits,
            {u: len(plans[u].m.turn_ids) for u in waits},
            {u: loaded[u].source_name for u in waits},
        )
        free = sorted(set(plans) - set(waits))
        await run.record(
            [
                (
                    "deleted",
                    ns,
                    u,
                    json.dumps(
                        {
                            "doc_id": loaded[u].row.doc_id,
                            "rev": loaded[u].row.revision,
                            "turns": len(plans[u].m.turn_ids),
                            "new": plans[u].new,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
                for u in free
            ]
        )
        if not free:
            continue
        res = await speaker_documents.remove_deleted(
            run.org, ns, free, erasure_id=run.erasure_id, held=held
        )
        if res.deferred:
            # A hold placed since `held` was read: the holds read now name it, else the
            # step runs again and judges the document anew.
            now = await legal_holds.held_documents(run.org, ns, res.deferred)
            waits = {u: ids for u in res.deferred if (ids := now.get(u, ()))}
            await _hold_waits(
                run,
                ns,
                waits,
                {u: len(plans[u].m.turn_ids) for u in waits},
                {u: loaded[u].source_name for u in waits},
            )
            if unnamed := len(res.deferred) - len(waits):
                raise SpeakerPurgeIncomplete(
                    f"{unnamed} deleted documents wait for their legal holds to be read"
                )
        removed += len(res.removed)
    return removed


def note_retitle(
    run: SpeakerRun, ns: str, titles: Mapping[str, str]
) -> Callable[[str, str], str | None]:
    """What a `document` rule's note becomes: the new title of a document the erasure
    retitled; "Meeting" (with a recording title's time) for a note that names the person
    while the erasure retitles anything and the admin did not keep that title; else None."""
    kept = _titles_of(run.scope, ns, "keep")
    retitles = retitling(run.scope)

    def answer(address: str, note: str) -> str | None:
        if address in titles:
            return titles[address]
        if not retitles or address_sha256(address) in kept:
            return None
        if text_names_person(note, run.person.needles) is None:
            return None
        m = _TRAILING_UTC.search(note)
        return f"Meeting · {m[1]} UTC" if m else "Meeting"

    return answer


def _retitled(run: SpeakerRun, ns: str) -> list[str]:
    held = run.items.held.get(ns, frozenset())
    return sorted(
        u for u, v in run.items.documents.get(ns, {}).items() if v.get("retitled") and u not in held
    )


async def _retitle_notes(run: SpeakerRun, ns: str) -> int:
    """The notes of the namespace's `document` exclusion rules that name the person: the
    title of the document each excluded, which a purge left as the one copy of it."""
    titles = await speaker_documents.head_titles(run.org, ns, _retitled(run, ns))
    return await source_rules.retitle_document_notes(run.org, ns, note_retitle(run, ns, titles))


async def note_residue(run: SpeakerRun, ns: str) -> int:
    """The notes `_retitle_notes` would still change, read under the governance lease
    without a write."""
    titles = await speaker_documents.head_titles(run.org, ns, _retitled(run, ns))
    retitle = note_retitle(run, ns, titles)
    left = 0

    def count(address: str, note: str) -> str | None:
        nonlocal left
        new = retitle(address, note)
        if new is not None and new != note:
            left += 1
        return None

    await source_rules.retitle_document_notes(run.org, ns, count)
    return left


# ============================================================
# speaker.purge_versions
# ============================================================


def _unheld(run: SpeakerRun, ns: str, by_uri: Mapping[str, Mapping[str, Any]]) -> list[str]:
    held = run.items.held.get(ns, frozenset())
    return sorted(u for u in by_uri if u not in held)


async def _held_since(
    run: SpeakerRun, ns: str, part: Sequence[str], by_uri: Mapping[str, Mapping[str, Any]]
) -> set[str]:
    """The addresses of `part` a hold placed since the rewrite covers, listed and left."""
    held = await legal_holds.held_set(run.org, ns)
    newly = await legal_holds.held_documents(run.org, ns, list(part), held=held)
    newly = {u: ids for u, ids in newly.items() if ids}
    if newly:
        await _hold_waits(run, ns, newly, {u: int(by_uri[u].get("turns") or 0) for u in newly})
    return set(newly)


def _document_counts(items: SpeakerItems, heads: Mapping[str, Mapping[str, int]]) -> dict[str, int]:
    """The counts of the unheld documents whose head is above the revision recorded."""
    out = dict.fromkeys(
        ("documents_rewritten", "turns_removed", "titles_rewritten", "found_after_preview"), 0
    )
    for ns, docs in items.documents.items():
        held = items.held.get(ns, frozenset())
        for uri, v in docs.items():
            if uri in held or heads.get(ns, {}).get(uri, -1) <= int(v.get("rev") or 0):
                continue
            out["documents_rewritten"] += 1
            out["turns_removed"] += int(v.get("turns") or 0)
            out["titles_rewritten"] += int(bool(v.get("retitled")))
            out["found_after_preview"] += int(bool(v.get("new")))
    return out


async def step_purge_versions(run: SpeakerRun) -> int:
    """Every version below each rewritten head, and every version of each deleted
    document removed; a hold placed since the rewrite wins."""
    purged = 0
    heads: dict[str, dict[str, int]] = {}
    for ns in run.scope.namespaces:
        docs = run.items.documents.get(ns, {})
        live = _unheld(run, ns, docs)
        below = await speaker_documents.version_heads(run.org, ns, live)
        heads[ns] = dict(below)
        for i in range(0, len(live), speaker_decisions.PURGE_BATCH):
            part = [u for u in live[i : i + speaker_decisions.PURGE_BATCH] if u in below]
            newly = await _held_since(run, ns, part, docs)
            res = await speaker_documents.purge_older_versions(
                run.org,
                ns,
                {u: below[u] for u in part if u not in newly},
                erasure_id=run.erasure_id,
                actor=run.actor,
            )
            if res.left:
                raise SpeakerPurgeIncomplete(
                    f"{len(res.left)} documents wait for a purge to finish"
                )
            purged += len(res.done)
        deleted = run.items.deleted.get(ns, {})
        gone = _unheld(run, ns, deleted)
        for i in range(0, len(gone), speaker_decisions.PURGE_BATCH):
            part = gone[i : i + speaker_decisions.PURGE_BATCH]
            newly = await _held_since(run, ns, part, deleted)
            res = await speaker_documents.purge_deleted(
                run.org,
                ns,
                {u: str(deleted[u].get("doc_id") or "") for u in part if u not in newly},
                erasure_id=run.erasure_id,
                actor=run.actor,
            )
            if res.left:
                raise SpeakerPurgeIncomplete(
                    f"{len(res.left)} deleted documents wait for a purge to finish"
                )
            purged += len(res.done)
    await _drop_answer_caches(
        run.org, {*run.scope.namespaces, *(k[0] for k in run.items.decisions)}
    )
    run.counts.update(_document_counts(run.items, heads))
    run.counts["titles_kept"] = sum(len(u) for u in run.items.titles_kept.values())
    run.counts["deleted_documents_purged"] = sum(
        len(_unheld(run, ns, d)) for ns, d in run.items.deleted.items()
    )
    await run.save()
    await _mark_pg_step(run, "speaker.purge_versions")
    return purged


async def _mark_pg_step(run: SpeakerRun, name: str) -> None:
    """Under Postgres, the step's mark once its last Postgres write committed: a restore
    taken after it skips the step, one taken before runs it again."""
    if not pg.enabled():
        return
    async with pg.transaction() as conn:
        await pg_ledger.mark_step(conn, run.org, run.erasure_id, name)


# ============================================================
# speaker.receipts
# ============================================================


async def receipt_scope(run: SpeakerRun) -> tuple[list[str], list[str]]:
    """(namespaces, spellings) of `speaker.receipts`. The namespaces: the stored scope's
    and every mirror they have had, a deleted one included, since a private receipt of a
    mirrored item is filed under the mirror's name. The spellings: the values those
    namespaces' receipts, ledger rows and spend rollup rows name the person by, lower-cased,
    less each address that names a Loom principal (`aliases.held_by_loom_principal`), whose
    rows only a user erasure takes. Every address is checked before the step sends a
    statement, once per run (`run.principals`), and a check that cannot be read raises, so
    the step never runs on a partial list."""
    from server.erasure.app.saga_steps import mirrors_of  # it imports this module

    mirrors = await mirrors_of(run.org, list(run.scope.namespaces))
    namespaces = list(dict.fromkeys([*run.scope.namespaces, *mirrors]))
    values = await steps_ledgers.speaker_values(
        run.org, namespaces, emails=run.person.emails, slack_ids=run.person.slack_ids
    )
    unmapped, addresses = sm.receipt_spellings(run.person, values)
    for a in sorted(addresses - run.principals.keys()):
        run.principals[a] = await aliases.held_by_loom_principal(run.org, a)
    return namespaces, sorted(unmapped | {a for a in addresses if not run.principals[a]})


async def step_receipts(run: SpeakerRun) -> int:
    """The receipts that name the person by an identifier that is no Loom user id, and
    their ledger rows scrubbed (`SPEAKER_RECEIPT_SQL`, `SPEAKER_EVENT_SQL`). A person found
    only by a transcript name, or only by a Loom principal's address, has no spelling:
    nothing is sent."""
    namespaces, spellings = await receipt_scope(run)
    if not spellings:
        return 0
    deleted = await steps_ledgers.delete_speaker_receipts(run.org, namespaces, spellings)
    return deleted + await steps_memory.scrub_speaker_events(run.org, namespaces, spellings)


# ============================================================
# verify.residue
# ============================================================


def returned_turns(d: LoadedDoc, item: Mapping[str, Any] | None, *, skip: frozenset[int]) -> int:
    """The head turns, outside `skip`, whose hash a recorded removal holds: a removed turn
    back under a label the match no longer ties to the person."""
    if not item:
        return 0
    removed = set(item.get("removed") or ())
    if not removed:
        return 0
    return sum(1 for t in d.turn_map.turns if t.turn_id not in skip and _turn_key(d, t) in removed)


def _turn_key(d: LoadedDoc, t: Turn) -> str:
    """The key `removed_turn_keys` records for one turn."""
    return sm.turn_sha256(t.speaker, sm.turn_body(d.text, t))[: sm.REMOVED_KEY_CHARS]


def _bump(out: dict[str, int], key: str, n: int) -> None:
    if n:
        out[key] = out.get(key, 0) + n


async def speaker_residue(run: SpeakerRun) -> dict[str, int]:
    """What the saga left, per census key, held documents skipped: turns, participants
    and titles still in a head, versions below a rewritten head, restorable deleted
    documents, late or recorded decisions still stored, rule notes still naming the
    person, receipts, ledger rows and spend rollup rows still naming them. Decision
    statements: a short count passes an erasure with rows live."""
    with decision_reads():
        return await _speaker_residue(run)


async def _speaker_residue(run: SpeakerRun) -> dict[str, int]:
    out: dict[str, int] = {}
    live = await candidates_all(run)
    gone = await candidates_all(run, deleted=True)
    for ns in run.scope.namespaces:
        held = run.items.held.get(ns, frozenset())
        docs = run.items.documents.get(ns, {})
        uris = sorted((set(docs) | set(live.get(ns, []))) - held)
        for page in _pages(uris):
            for uri, d in (await speaker_documents.load_current(run.org, ns, page)).items():
                p = plan_document(run, ns, d)
                skip = frozenset(p.m.turn_ids) if p is not None else frozenset()
                _bump(out, "loom.discussion_turns", returned_turns(d, docs.get(uri), skip=skip))
                if p is None:
                    continue
                _bump(out, "loom.discussion_turns", len(p.m.turn_ids) + len(p.m.participants))
                _bump(out, "loom.documents", int(p.retitle_at is not None and _titled(d, p)))
        deleted = run.items.deleted.get(ns, {})
        fresh = sorted(set(gone.get(ns, [])) - set(deleted) - held)
        for page in _pages(fresh):
            for d in (await speaker_documents.load_deleted(run.org, ns, page)).values():
                p = plan_document(run, ns, d)
                if p is not None and (p.m.turn_ids or p.m.participants):
                    _bump(out, "loom.documents", 1)
        below = await speaker_documents.version_heads(run.org, ns, _unheld(run, ns, docs))
        for table, n in (await speaker_documents.version_residue(run.org, ns, below)).items():
            _bump(out, f"versions:{table}", n)
        unheld_deleted = {u: str(deleted[u].get("doc_id") or "") for u in _unheld(run, ns, deleted)}
        for key, n in (
            await speaker_documents.deleted_residue(run.org, ns, unheld_deleted)
        ).items():
            _bump(out, key, n)
        late = await speaker_decisions.late_edges(
            run.org, ns, _revisions(run.items, ns), _since(run)
        )
        _bump(out, "loom.decision_sources", sum(1 for k in late if in_reach(run.scope, k)))
        _bump(out, "notes:loom.knowledge_source_rules", await note_residue(run, ns))
    for key, n in (await speaker_decisions.residue(run.org, list(run.items.decisions))).items():
        _bump(out, key, n)
    namespaces, spellings = await receipt_scope(run)
    counted = await steps_ledgers.count_speaker_rows(run.org, namespaces, spellings)
    for table, n in counted.items():
        _bump(out, table if table in steps_ledgers.RECEIPT_TABLES else f"events:{table}", n)
    return out


def _titled(d: LoadedDoc, p: Plan) -> bool:
    """Whether a neutral title is still due: the head's title is not the one it gets."""
    if p.retitle_at is None:
        return False
    return d.row.title != speaker_text.NEUTRAL_TITLE.format(p.retitle_at)


async def step_verify(run: SpeakerRun, holder: dict[str, Any]) -> int:
    """The census, once every write that read the entries before `speaker.suppress`, and
    every extraction that read a page before its rewrite, has landed."""
    from server.erasure.app.saga_steps import ErasureResidueError  # it imports this module

    suppressed = _parse_iso(run.detail.get("suppressed_at"))
    if suppressed is not None:
        left = (suppressed + timedelta(seconds=SETTLE_S) - naive_utc_now()).total_seconds()
        if left > 0:
            await asyncio.sleep(left)
    await _wait_for_turns(run)
    per_table = await speaker_residue(run)
    holder["per_table"] = per_table
    holder["count"] = sum(per_table.values())
    holder["verified_at"] = datetime.now(UTC).replace(tzinfo=None)
    if holder["count"]:
        raise ErasureResidueError(per_table)
    return 0


SpeakerStep = tuple[str, Callable[[SpeakerRun], Awaitable[int]]]
# Names are stored in steps_completed: renaming one reruns it.
SPEAKER_STEPS: tuple[SpeakerStep, ...] = (
    ("speaker.suppress", step_suppress),
    ("speaker.decisions", step_decisions),
    ("speaker.rewrite", step_rewrite),
    ("speaker.receipts", step_receipts),
    ("speaker.purge_versions", step_purge_versions),
)


async def replay_steps(
    org: str,
    erasure_id: str,
    scope_value: str,
    row: RequestRow,
    steps: Sequence[tuple[str, Any]],
) -> None:
    """`steps` of a completed speaker saga again after a restore, under its claim: the
    entries written again, exactly the recorded decisions purged, every recorded head
    rewritten if it holds the person again, versions below each recorded head purged."""
    from server.erasure.app.saga_steps import ErasureStepError
    from server.erasure.store import mutations as erasure_mutations

    async with saga_claim(org, erasure_id):
        run = await start_run(org, erasure_id, scope_value, row, replay=True)

        async def save() -> None:
            row["detail"] = json.dumps(run.detail, sort_keys=True, separators=(",", ":"))

        run.save = save
        for name, step in steps:
            with erasure_mutations.step_scope(name):
                try:
                    await step(run)
                except Exception as e:  # any step error is reported as that step's
                    raise ErasureStepError(name, e) from e


# ============================================================
# Decisions mined from a held document
# ============================================================


def _meta(d: LoadedDoc) -> ItemMeta:
    return ItemMeta(
        item_id=d.source_uri,
        address=d.source_uri,
        item_type=d.item_type,
        item_time=d.item_time,
        title=d.row.title,
        topic=d.turn_map.topic,
    )


def _item(d: LoadedDoc) -> DiscussionItem:
    return DiscussionItem(_meta(d), d.row.title, d.text, d.turn_map, {})


async def _discussion_head(org: str, namespace: str, source_uri: str) -> bool:
    """Whether the document's head is a live meeting or chat."""
    facts = (await document_state.head_facts(org, namespace, [source_uri])).get(source_uri)
    return facts is not None and not facts.deleted and bool(discussion_kind(facts.metadata))


async def after_mined(org: str, namespace: str, source_uri: str) -> int:
    """The decisions just mined from a held discussion document that quote a person an
    entry of the namespace keeps out: memory is not held, so they go now. Their keys are
    written on the document's wait row first, and the keys that row names already, which
    an earlier purge left unconfirmed and no read finds again, are purged with them.
    SpeakerPurgeIncomplete when a key is still unconfirmed: the mining try fails, and the
    next one, or the release, purges the row's keys again. 0, with one keyed read, in a
    namespace with no entry; 0 for a head that is absent, deleted or no meeting or chat,
    also when the entries cannot be read (SuppressionUnreadable only for a meeting or
    chat)."""
    try:
        sup = await suppression.suppressor(org, namespace)
    except suppression.SuppressionUnreadable:
        if not await _discussion_head(org, namespace, source_uri):
            return 0
        raise
    if not sup.entries or not await _discussion_head(org, namespace, source_uri):
        return 0
    d = (await speaker_documents.load_current(org, namespace, [source_uri])).get(source_uri)
    if d is None:
        return 0
    address = address_sha256(source_uri)
    hold_ids: tuple[int, ...] | None = None
    found: list[tuple[SuppressionEntry, set[MemoryKey], int]] = []
    for hit in sup.hits(_item(d)):
        m = match_turn_map(hit.person, d.turn_map, d.text, selected=hit.selected_for(address))
        if not m.turn_ids:
            continue
        if hold_ids is None:
            held = await legal_holds.held_set(org, namespace)
            hold_ids = (
                ()
                if held.empty()
                else (
                    await legal_holds.held_documents(org, namespace, [source_uri], held=held)
                ).get(source_uri, ())
            )
        if not hold_ids:
            return 0
        se = await speaker_entries.entry(org, namespace, hit.entry_id)
        if se is not None:
            found.append((se, await _in_reach(org, namespace, d, m, se), len(m.turn_ids)))
    keys: set[MemoryKey] = set()
    left: set[MemoryKey] = set()
    for se, mine, turns in found:
        recorded = await hold_waits.waiting_decision_keys(org, namespace, se.erasure_id, source_uri)
        if mine:
            await hold_waits.record_waits(
                org,
                namespace,
                se.erasure_id,
                "speaker",
                {source_uri: hold_ids or ()},
                reference=se.reference,
                suppression_entry=se.entry_id,
                turns={source_uri: turns},
                source_names={source_uri: d.source_name},
                reopen_done=True,
                decision_keys={source_uri: [key_text(k) for k in mine]},
            )
        if wanted := mine | {key_of(k) for k in recorded}:
            left.update(
                await speaker_decisions.purge(org, sorted(wanted), erasure_id=se.erasure_id)
            )
            keys |= wanted
    if keys:
        await _drop_answer_caches(org, {namespace, *(k[0] for k in keys)})
    if left:
        raise SpeakerPurgeIncomplete(f"{len(left)} decisions wait for a purge to finish")
    return len(keys)


async def _in_reach(
    org: str, namespace: str, d: LoadedDoc, m: DocMatch, se: SuppressionEntry
) -> set[MemoryKey]:
    """The decisions mined from `d` that the entry's erasure purges: quoting the person
    (naming them too, when it asked), each in a namespace of its reach."""
    return {
        f.key
        for f in await _found_for_entry(org, namespace, d, m, se)
        if _wanted(f, bool(se.include_naming_decisions)) and se.reaches(f.key[0])
    }


async def _found_for_entry(
    org: str, namespace: str, d: LoadedDoc, m: DocMatch, se: SuppressionEntry
) -> list[speaker_decisions.FoundDecision]:
    runs: dict[str, set[tuple[str, ...]]] = {}
    labels: dict[str, frozenset[str]] = {}
    turn_ids: dict[str, tuple[int, frozenset[int]]] = {}
    _matched(runs, labels, turn_ids, d, m)
    return await speaker_decisions.find_decisions(
        org,
        namespace,
        runs,
        person_labels=labels,
        person_turn_ids=turn_ids,
        needles=se.person.needles,
        include_naming=bool(se.include_naming_decisions),
    )


# ============================================================
# Release runner
# ============================================================


def _release_retitle(se: SuppressionEntry, d: LoadedDoc) -> datetime | None:
    address = address_sha256(d.source_uri)
    if d.item_type in _SLACK_ITEMS or d.turn_map.kind == "chat" or address in se.kept_titles:
        return None
    if not (se.retitle_later or address in se.retitled):
        return None
    if text_names_person(f"{d.row.title} {d.turn_map.topic}", se.person.needles) is None:
        return None
    return speaker_text.neutral_title_time(d.turn_map, d.row.ingested_at)


async def erase_released(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[dict[str, Any]],
) -> None:
    """The speaker erasure of documents a released hold kept: their decisions that quote
    the person purged, the live heads rewritten, the deleted ones removed for good, the
    versions below purged. ReleaseLeft for those still held, conflicted twice, leaky,
    still holding the person, or with a decision not confirmed purged. Decision
    statements: a short read reports a document erased with the person still stored."""
    with decision_reads():
        await _erase_released(org, namespace, docs, erasure_id=erasure_id, rows=rows)


async def _erase_released(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[dict[str, Any]],
) -> None:
    entry_id = str(rows[0].get("suppression_entry") or "") if rows else ""
    if not entry_id:
        return
    se = await speaker_entries.entry(org, namespace, entry_id)
    if se is None:
        # A namespace erasure removed the entry with the namespace's documents. The keys
        # the rows name may lie in other namespaces of the entry's reach: they still go.
        await _purge_recorded(org, namespace, erasure_id, rows)
        return
    row_of = {str(r["source_uri"]): r for r in rows}
    left: set[str] = set()
    removed: dict[str, frozenset[str]] = {}
    clean: list[str] = []
    for page in _pages(list(docs)):
        loaded = await speaker_documents.load_current(org, namespace, page)
        tomb = await speaker_documents.load_deleted(
            org, namespace, [u for u in page if u not in loaded]
        )
        held = await legal_holds.held_set(org, namespace)
        newly = await legal_holds.held_documents(
            org, namespace, sorted({*loaded, *tomb}), held=held
        )
        left |= {u for u, ids in newly.items() if ids}
        for uri, d in loaded.items():
            if uri in left:
                continue
            m = match_turn_map(
                se.person, d.turn_map, d.text, selected=se.selected_for(address_sha256(uri))
            )
            retitle_at = _release_retitle(se, d)
            if not await _release_decisions(org, namespace, se, erasure_id, row_of.get(uri), d, m):
                left.add(uri)
                continue
            if m.turn_ids or m.participants or retitle_at is not None:
                removed[uri] = frozenset(sm.removed_turn_keys(d.turn_map, d.text, m.turn_ids))
                r = await speaker_documents.rewrite_document(
                    org,
                    namespace,
                    d,
                    m,
                    retitle_at,
                    erasure_id=erasure_id,
                    actor=speaker_text.SPEAKER_ERASURE_ACTOR,
                )
                if r.conflict:
                    r = await _release_again(org, namespace, uri, se, erasure_id)
                if r.conflict or r.leaked:
                    left.add(uri)
                    continue
            clean.append(uri)
        free = {u: d for u, d in tomb.items() if u not in left}
        left |= await _release_deleted(
            org, namespace, se, free, held=held, erasure_id=erasure_id, row_of=row_of
        )
        for uri in page:
            # A document purged whole since: only the keys its row names are left to purge.
            if uri not in loaded and uri not in tomb and uri not in left:
                if not await _release_decisions(org, namespace, se, erasure_id, row_of.get(uri)):
                    left.add(uri)
    below = await speaker_documents.version_heads(
        org, namespace, [u for u in clean if u not in left]
    )
    res = await speaker_documents.purge_older_versions(
        org, namespace, below, erasure_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
    )
    left |= set(res.left)
    left |= await document_residue(org, namespace, se, [u for u in clean if u not in left], removed)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


async def _release_deleted(
    org: str,
    namespace: str,
    se: SuppressionEntry,
    tomb: Mapping[str, LoadedDoc],
    *,
    held: HeldSet,
    erasure_id: str,
    row_of: Mapping[str, dict[str, Any]],
) -> set[str]:
    """The deleted documents of a release page that hold the person: their decisions
    purged, then each removed for good. Answers the addresses left: a decision not
    confirmed gone, a hold the removal found, rows a purge left."""
    left: set[str] = set()
    gone: dict[str, str] = {}
    for uri, d in tomb.items():
        m = match_turn_map(
            se.person, d.turn_map, d.text, selected=se.selected_for(address_sha256(uri))
        )
        if not await _release_decisions(org, namespace, se, erasure_id, row_of.get(uri), d, m):
            left.add(uri)
        elif m.turn_ids or m.participants:
            gone[uri] = d.row.doc_id
    if gone:
        removal = await speaker_documents.remove_deleted(
            org, namespace, sorted(gone), erasure_id=erasure_id, held=held
        )
        # A hold the removal found keeps the document restorable: it waits on.
        left |= set(removal.deferred)
        gone = {u: doc_id for u, doc_id in gone.items() if u not in left}
    if gone:
        res = await speaker_documents.purge_deleted(
            org, namespace, gone, erasure_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
        )
        left |= set(res.left)
        residue = await speaker_documents.deleted_residue(org, namespace, gone)
        if any(residue.values()):
            left |= set(gone) - set(res.done)
    return left


async def _release_again(
    org: str, namespace: str, uri: str, se: SuppressionEntry, erasure_id: str
) -> Rewritten:
    fresh = (await speaker_documents.load_current(org, namespace, [uri])).get(uri)
    if fresh is None:
        return Rewritten(False, False, 0, 0, 0, False)
    m = match_turn_map(
        se.person, fresh.turn_map, fresh.text, selected=se.selected_for(address_sha256(uri))
    )
    retitle_at = _release_retitle(se, fresh)
    if not (m.turn_ids or m.participants or retitle_at is not None):
        return Rewritten(False, False, fresh.row.revision, 0, 0, False)
    return await speaker_documents.rewrite_document(
        org,
        namespace,
        fresh,
        m,
        retitle_at,
        erasure_id=erasure_id,
        actor=speaker_text.SPEAKER_ERASURE_ACTOR,
    )


async def _release_decisions(
    org: str,
    namespace: str,
    se: SuppressionEntry,
    erasure_id: str,
    row: dict[str, Any] | None,
    d: LoadedDoc | None = None,
    m: DocMatch | None = None,
) -> bool:
    """The decisions of a released document purged: the in-reach ones that quote the
    person in `d` (matched as `m`), and those its wait row names, which a purge before
    left unconfirmed (their heads gone, so no read finds them). The found keys are written
    on the row before the purge. Whether every one was confirmed: until then the caller
    keeps the text and the row waits."""
    found = await _in_reach(org, namespace, d, m, se) if d and m and m.turn_ids else set()
    if row is not None:
        await hold_waits.note_decision_keys(row, [key_text(k) for k in found])
    return not await _purge_keys(org, namespace, found | _recorded(row), erasure_id=erasure_id)


def _recorded(row: Mapping[str, Any] | None) -> set[MemoryKey]:
    """The decision keys a wait row names."""
    return {key_of(k) for k in row.get("decision_keys") or ()} if row is not None else set()


async def _purge_keys(
    org: str, namespace: str, keys: set[MemoryKey], *, erasure_id: str
) -> set[MemoryKey]:
    """`keys` purged and the cached answers of their namespaces dropped: the keys still
    unconfirmed."""
    if not keys:
        return set()
    left = await speaker_decisions.purge(org, sorted(keys), erasure_id=erasure_id)
    await _drop_answer_caches(org, {namespace, *(k[0] for k in keys)})
    return set(left)


async def _purge_recorded(
    org: str, namespace: str, erasure_id: str, rows: Sequence[Mapping[str, Any]]
) -> None:
    """The decision keys `rows` name purged. ReleaseLeft naming each row a key of which is
    still unconfirmed."""
    by_uri = {str(r["source_uri"]): _recorded(r) for r in rows}
    keys: set[MemoryKey] = set().union(*by_uri.values())
    if left := await _purge_keys(org, namespace, keys, erasure_id=erasure_id):
        raise hold_waits.ReleaseLeft(sorted(u for u, ks in by_uri.items() if ks & left))


async def document_residue(
    org: str,
    namespace: str,
    se: SuppressionEntry,
    uris: Sequence[str],
    removed: Mapping[str, frozenset[str]],
) -> set[str]:
    """The addresses of `uris` whose head still holds the person (a turn, a participant,
    a title, or a removed turn's hash), or a row below its head."""
    out: set[str] = set()
    for page in _pages(list(uris)):
        loaded = await speaker_documents.load_current(org, namespace, page)
        for uri, d in loaded.items():
            m = match_turn_map(
                se.person, d.turn_map, d.text, selected=se.selected_for(address_sha256(uri))
            )
            if m.turn_ids or m.participants or _release_retitle(se, d) is not None:
                out.add(uri)
                continue
            gone = removed.get(uri, frozenset())
            if gone and any(_turn_key(d, t) in gone for t in d.turn_map.turns):
                out.add(uri)
        below = await speaker_documents.version_heads(
            org, namespace, [u for u in loaded if u not in out]
        )
        if below:
            by_table = await speaker_documents.version_residue(org, namespace, below)
            if any(by_table.values()):
                out |= set(below)
    return out


# ============================================================
# Removal requests an erasure answers
# ============================================================


async def after_saga(org: str, erasure_id: str) -> None:
    """A completed speaker saga, its completed row written, resolves the removal requests
    taken for it, or records on them that it completed while documents wait on a legal
    hold (`removal_requests.after_saga`). The saga stays completed whatever this does."""
    try:
        await removal_requests.after_saga(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — a completed erasure never fails on its request
        log.warning("erasure %s: removal requests not finished: %s", erasure_id, type(e).__name__)
        degradations.partial("erasure", "removal_request_unfinished", e)


async def after_abandoned(org: str, erasure_id: str) -> None:
    """A speaker saga the recovery worker abandoned hands the removal requests taken for
    it back to their assignees (`removal_requests.after_abandoned`). The abandonment
    stands whatever this does."""
    try:
        handed = await removal_requests.after_abandoned(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — the abandonment is recorded whatever its requests do
        log.warning(
            "erasure %s: removal requests not handed back: %s", erasure_id, type(e).__name__
        )
        pass_context.note_failure(e, "erasure.removal_requests")
        return
    if handed:
        log.info("erasure %s abandoned: %d removal requests handed back", erasure_id, handed)


hold_waits.RELEASE_RUNNERS["speaker"] = hold_waits.ReleaseRunner(
    run=erase_released, finished=removal_requests.after_waits_done
)
