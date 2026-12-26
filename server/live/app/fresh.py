"""A fresh read: one cited copy re-read upstream through its source's own credential, in
one `verify` leg of the broker, answered as the item's current state (`Fresh`) or why
none was read (`FreshUnavailable`).

`item_of` names the copy a document row is (`FreshItem`), or None for a row no reader
can re-read. `verify` reads it:

- the caller's role on the source's namespace is checked before the registry is read, so
  a namespace the caller may not read says nothing of its sources and reads
  `not_permitted`;
- a shared source reads under its own credential, a connected one only for its owner,
  under the owner's own account: a connected source whose owner no longer has standing,
  or one read other than in its owner's own sign-in session or under their personal
  agent token signed with `live_accounts` (`connected_accounts.reading_subject`), reads
  `not_permitted`;
- a source neither shared nor connected, a kind with no reader, an address its reader
  does not bind, a copy of an earlier source of the same name and a shared source's
  mirrored copy of a kind whose reader reads no access list read `no_binding`;
- a mirrored copy and a copy of a connected source read as one person, so a read for an
  audience other than the caller or the person it reads as (`LiveReach.narrowed`)
  answers them `not_permitted`;
- a copy one of the source's active exclusion rules removes, judged on the copy as
  stored, reads `excluded`, and its upstream is not read: like the sync gate, a fresh
  read applies a rule from its save, a rule whose change is still pending included.
  Rules that cannot be read answer `unavailable`;
- a source its admin paused reads `unavailable`, and its upstream is not read. The pause
  is judged after every answer above, none of which reads the upstream, so a caller
  refused for an unpaused source is refused alike for a paused one and learns nothing
  of the pause, and an excluded copy reads `excluded` paused or not;
- a copy in a mirror is shown only when the item's current access list, as read now,
  admits the caller. A list that leaves the caller out reads `no_access` and nothing
  else. A list the reader did not read, access evidence that cannot be read, and a
  shared source's credential the upstream refused for the item read `unavailable`,
  since none shows the caller lost access; the access step runs inside the leg, so its
  audit row records why;
- an item that is gone, moved or changed asks its source's sync to run, once a source
  within `FRESH_SYNC_SPACING_S`. The copy itself is never written: retiring it stays
  with the sync's own evidence.

The leg's audit row and, for an item gone, moved or changed, its source's sync request
are the only writes a fresh read makes. A mirrored or connected item is read as private
work, so its row names neither the item nor its outcome; a row filed under an
`audit_namespace` (a permission recheck's, under the copy's mirror) names no item and
keeps its outcome codes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from server.auth.context import current_auth
from server.core import background, request_work
from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.fresh import (
    PERMALINK_MAX,
    REVISION_MAX,
    STATUS_MAX,
    TITLE_MAX,
    Fresh,
    FreshItem,
    FreshUnavailable,
)
from server.core.hashing import sha256_text
from server.core.naming import is_mirror_name
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import document_access
from server.knowledge.domain.access_list import UNREAD, owned_by
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    json_object,
    mirror_synced,
    source_tag,
)
from server.live.app import broker
from server.live.app.reach import LiveReach
from server.live.domain.model import (
    EngineAnswer,
    Leg,
    LegContext,
    LegFailure,
    LegResult,
    Operation,
    Registration,
)
from server.observability import metrics
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.read_item import ItemRead, ReaderEntry, ReadUnavailable
    from server.knowledge.domain.sources import KnowledgeSource

log = logging.getLogger(__name__)

# One sync request a source a minute, however many reads find its items changed.
FRESH_SYNC_SPACING_S: Final = 60.0  # not a setting: a fixed spacing of sync requests
_SYNC_ASKED: TtlCache[tuple[str, str], bool] = TtlCache(
    FRESH_SYNC_SPACING_S, name="live.fresh_sync_asked", maxsize=4096
)


def item_of(org: str, namespace: str, document: Mapping[str, Any]) -> FreshItem | None:
    """The copy `document` is, as a fresh read re-reads it for a caller who named the
    source's `namespace`, or None when no reader can: a row no source sync wrote, of a
    kind with no reader, at an address its reader does not bind, outside `namespace` or
    without its source's tag, or in a mirror without a registration's id. `verify`
    checks that the source is registered in `namespace` and that a mirrored copy is its
    registration's."""
    from server.knowledge.app import read_item

    raw = document.get("metadata") or {}
    metadata = raw if isinstance(raw, Mapping) else json_object(str(raw))
    kind = str(metadata.get("source_kind") or "")
    name = str(metadata.get("source_name") or "")
    uri = str(document.get("source_uri") or "")
    if not (kind and name and uri) or document.get("actor") != SYNC_WORKER_ACTOR:
        return None
    entry = read_item.reader_for(kind)
    if entry is None or not entry.binds(uri):
        return None
    tags = [str(tag) for tag in document.get("tags") or ()]
    copy_namespace = str(document.get("namespace") or "")
    mirrored = is_mirror_name(copy_namespace)
    source_id = document_access.source_id(uri, tags) if mirrored else ""
    if mirrored and not source_id:
        return None
    if not mirrored and (copy_namespace != namespace or source_tag(name) not in tags):
        return None
    return FreshItem(
        org=org,
        namespace=namespace,
        source_name=name,
        kind=kind,
        upstream_id=str(metadata.get("ingested_from") or ""),
        stored_revision=str(metadata.get("source_revision") or ""),
        stored_sha256=str(document.get("content_sha256") or ""),
        mirrored=mirrored,
        source_uri=uri,
        copy_namespace=copy_namespace,
        source_id=source_id,
        stored=MappingProxyType(entry.stored(metadata)),
    )


async def verify(
    item: FreshItem,
    reach: LiveReach,
    *,
    deadline: float | None = None,
    audit_namespace: str = "",
) -> Fresh | FreshUnavailable:
    """`item` as its upstream reads it now, for the caller `reach` names, read until the
    monotonic `deadline` (default `knowledge_live_search_timeout_s` from now). Under an
    audience that narrows the read (`LiveReach.narrowed`), a mirrored copy and a copy of a
    connected source answer `not_permitted`, unread. The leg's `live.leg` audit row is
    filed under `audit_namespace`, '' for the namespace of the source's registration.
    Raises nothing but the caller's own cancellation."""
    from server.knowledge.app import read_item

    if deadline is None:
        deadline = time.monotonic() + settings.knowledge_live_search_timeout_s
    entry = read_item.reader_for(item.kind)
    if entry is None:
        # Counted as `other`, so the metric's kind stays a registered reader's.
        metrics.record_live_verify(kind="other", outcome="no_binding")
        return FreshUnavailable(reason="no_binding")
    if not entry.binds(item.source_uri):
        return _done(item, FreshUnavailable(reason="no_binding"))
    # Before the registry is read, so a namespace the caller may not read says nothing. A
    # reach that cannot be read answers `unavailable` whatever its org, as a leg's does:
    # `LiveReach.admits` answers None for it.
    admitted = (
        await reach.admits(item.namespace) if reach.unreadable or reach.org == item.org else False
    )
    if admitted is None:
        return _done(item, FreshUnavailable(reason="unavailable"))
    if not admitted:
        return _done(item, FreshUnavailable(reason="not_permitted"))
    try:
        src = await read_item.source(item.org, item.namespace, item.source_name)
        refusal = None if src is None else await _refusal(item, src)
    except Exception as e:  # noqa: BLE001 — a store that cannot be read fails the fresh read, never the request
        log.warning("fresh read: the source could not be read: %s", type(e).__name__)
        return _done(item, FreshUnavailable(reason="unavailable"))
    if src is None:
        return _done(item, FreshUnavailable(reason="no_binding"))
    if refusal is not None:
        return _done(item, refusal)
    if item.mirrored and src.credential_mode == "shared" and not entry.reads_access:
        # Only a list could admit the caller here, and the reader reads none: its
        # upstream is not asked.
        return _done(item, FreshUnavailable(reason="no_binding"))
    if not (item.mirrored or src.credential_mode == "connected"):
        return await _reread(item, src, entry, reach, deadline, audit_namespace)
    # A mirrored copy or a person's own account reads as that one person, never for an
    # audience that narrows the read, and before the request is marked as theirs.
    if reach.narrowed:
        return _done(item, FreshUnavailable(reason="not_permitted"))
    # A mirrored copy or a person's own account: read as their private work, in a
    # response that carries the privacy flag.
    with private_work():
        if not request_work.mark_mirrored():
            return _done(item, FreshUnavailable(reason="unavailable"))
        return await _reread(item, src, entry, reach, deadline, audit_namespace)


async def _refusal(item: FreshItem, src: KnowledgeSource) -> FreshUnavailable | None:
    """Why `src` cannot re-read `item`, or None when it can: `no_binding` for another
    kind, a copy written under another registration or access, or a credential that is
    neither shared nor connected; `not_permitted` for a connected source whose owner no
    longer has standing, or one read other than in its owner's own sign-in session or
    under their personal agent token signed with `live_accounts`."""
    from server.knowledge.app import connected_accounts

    if (
        src.kind != item.kind
        or src.credential_mode not in ("shared", "connected")
        or item.mirrored != (src.access == MIRRORED_ACCESS)
        # A mirrored copy is its registration's by id: a later source of the same name
        # owns none of an earlier one's copies.
        or (item.mirrored and (item.source_id != src.source_id or not mirror_synced(src)))
    ):
        return FreshUnavailable(reason="no_binding")
    if src.credential_mode == "connected":
        try:
            _, subject = await connected_accounts.reading_subject(current_auth())
        except (AuthInsufficientError, ValidationError):
            return FreshUnavailable(reason="not_permitted")
        if subject != src.owner_subject:
            return FreshUnavailable(reason="not_permitted")
    return None


async def _reread(
    item: FreshItem,
    src: KnowledgeSource,
    entry: ReaderEntry,
    reach: LiveReach,
    deadline: float,
    audit_namespace: str,
) -> Fresh | FreshUnavailable:
    """`item` re-read upstream in one `verify` leg, on the budget `src`'s sync turns draw
    on. With nothing read: `excluded` when one of `src`'s exclusion rules removes the
    copy, else `unavailable` when `src`'s admin paused it. `verify` calls it only once
    every one of its refusals has passed, so the pause is told only to a caller an
    unpaused source would be read for, of a copy no rule removes."""
    from server.knowledge.app import read_item, source_draw

    try:
        excluded = await read_item.excluded(src, item.source_uri)
    except Exception as e:  # noqa: BLE001 — rules that cannot be read refuse the read, as they block a sync turn
        log.warning("fresh read: the exclusion rules could not be read: %s", type(e).__name__)
        return _done(item, FreshUnavailable(reason="unavailable"))
    if excluded:
        return _done(item, FreshUnavailable(reason="excluded"))
    if src.paused:
        # A paused source starts no live read. Judged after the rules, which read only
        # what Loom stored, so an excluded copy reads `excluded` as for an unpaused one.
        return _done(item, FreshUnavailable(reason="unavailable"))
    box: list[ItemRead] = []

    async def runner(leg: Leg, ctx: LegContext) -> EngineAnswer:
        opts = read_item.ReadOptions(
            # Only a copy written without a revision is told changed by its text, which is
            # hashed and never served.
            text=not item.stored_revision,
            deadline=ctx.deadline,
            upstream_id=item.upstream_id,
            stored_revision=item.stored_revision,
            stored=item.stored,
        )
        got = await read_item.read_once(src, entry, item.source_uri, opts)
        if isinstance(got, read_item.ReadUnavailable):
            raise _failure(got)
        # Inside the leg, so its row records why the access step gave no answer; the
        # evidence reads hold the source's slot and count as provider wait.
        box[:] = [await _admitted(item, src, got, reach) if item.mirrored else got]
        return EngineAnswer()

    credential_id, upstream = source_draw.key_parts(src)
    leg = Leg(
        id=f"fresh:{item.kind}",
        registration=Registration(
            org=item.org,
            namespace=item.namespace,
            source_name=src.name,
            source_id=src.source_id,
            engine="native",
            credential_mode="service" if src.credential_mode == "shared" else "connected",
            generation=int(src.version),
            owner=src.owner_subject,
        ),
        kind="verify",
        runner=runner,
        # Names the leg in its `live.leg` audit row (operation_id, digest) and its span. The
        # cache never answers it: the broker caches no `verify` leg.
        operation=Operation(
            id=item.kind,
            kind="get",
            title="Fresh read",
            description="One cited item as its upstream reads it now.",
        ),
        named=True,
        credential_id=credential_id,
        upstream=upstream,
        declared=source_draw.declared_of(src),
        locator=item.source_uri,
        audit_namespace=audit_namespace,
    )
    (res,) = await broker.run([leg], deadline, reach)
    if res.state != "searched" or not box:
        return _done(item, unavailable_of(res))
    return _done(item, await _fresh(item, src, box[0]), src=src)


def _failure(got: ReadUnavailable) -> LegFailure:
    """The leg failure of a reader that read nothing. A credential refused is this
    source's alone, never the upstream's health, so it frees the breaker; an upstream
    failure is run once more, then counts against it."""
    if got.reason == "rate_limited":
        return LegFailure("rate_limited", None, retry_after_s=got.retry_after_s, breaker=False)
    if got.reason == "deadline":
        return LegFailure("cut_off", "deadline")
    if got.reason == "credential":
        return _refused()
    return LegFailure("unavailable", "upstream_error", transient=True)


def _refused() -> LegFailure:
    """The leg failure of an upstream that refused the source's credential: the source's
    alone, which frees the breaker."""
    return LegFailure(
        "unavailable", "upstream_error", detail={"class": "access_denied", "identifier": ""}
    )


async def _admitted(
    item: FreshItem, src: KnowledgeSource, read: ItemRead, reach: LiveReach
) -> ItemRead:
    """`read`, of a copy in a mirror, as the caller `reach` names may see it: `no_access`
    when the item's current access list leaves the caller out. Raises the leg's failure
    when the read shows neither way: a shared source's own credential refused the item,
    which says the source lost it, not the caller; no list was read; or the access
    evidence cannot be read."""
    from server.knowledge.app import read_item, source_access

    if read.state == "no_access" and src.credential_mode == "shared":
        raise _refused()
    if read.state != "present":
        return read
    access = read.access or UNREAD
    if src.credential_mode == "connected":
        # Read through the owner's own account, as the sync writes the list.
        access = owned_by(access, src.owner_subject)
    admits = await source_access.current_access_admits(
        item.org,
        item.copy_namespace,
        src.source_id,
        access,
        reader=reach.reader,
        bound_s=source_access.membership_bound_s(src),
        bot=reach.bot,
        reads_as=src.reads_as,
        evidence=src.group_evidence,
    )
    if admits is None:
        raise LegFailure("unavailable", "reach_unverified", breaker=False)
    return read if admits else read_item.ItemRead(state="no_access")


# Why the broker skips a leg that no retry runs: whom it would run as, or the audience.
_NOT_PERMITTED_SKIPS: Final = frozenset({"identity", "owner", "audience"})


def unavailable_of(res: LegResult) -> FreshUnavailable:
    """Why a fresh read whose leg ended `res` without an answer read nothing:
    `rate_limited` with the wait, `deadline` for a leg cut off, `not_permitted` for one
    the caller's reach refused or skipped for whom it runs as or the audience, and
    `unavailable` for any other."""
    if res.state == "rate_limited":
        return FreshUnavailable(reason="rate_limited", retry_after_s=res.retry_after_s)
    if res.state == "cut_off":
        return FreshUnavailable(reason="deadline")
    if res.state == "not_found" or (res.state == "skipped" and res.reason in _NOT_PERMITTED_SKIPS):
        return FreshUnavailable(reason="not_permitted")
    return FreshUnavailable(reason="unavailable")


async def _fresh(item: FreshItem, src: KnowledgeSource, read: ItemRead) -> Fresh | FreshUnavailable:
    """The answer of a reader that read `read`, a mirrored copy's as the caller may see
    it (`_admitted`). With no revision to compare, the text is compared as the sync
    stores it: without the boilerplate the source's profile strips
    (`source_profile.strip_text`, its rules held a minute)."""
    from server.knowledge.app import source_profile

    if read.state == "unknown":
        return FreshUnavailable(reason="unavailable")
    if read.state == "no_access":
        return Fresh(read_at=utc_now(), changed=False, state="no_access")
    if read.state != "present" or read.changed:
        changed = True
    elif read.revision and item.stored_revision:
        changed = read.revision != item.stored_revision
    elif read.text is not None and item.stored_sha256:
        stored = await source_profile.strip_text(src, read.text, cached=True)
        changed = sha256_text(stored) != item.stored_sha256
    else:
        changed = False
    return Fresh(
        read_at=utc_now(),
        changed=changed,
        state=read.state,
        revision=_cut(read.revision, REVISION_MAX),
        source_modified_at=read.source_modified_at,
        status=_cut(read.status, STATUS_MAX),
        title=_cut(read.title, TITLE_MAX),
        permalink=_cut(read.permalink, PERMALINK_MAX),
    )


def _cut(value: str | None, bound: int) -> str | None:
    return value[:bound] if value is not None else None


def _done(
    item: FreshItem, result: Fresh | FreshUnavailable, *, src: KnowledgeSource | None = None
) -> Fresh | FreshUnavailable:
    """`result`, counted; an item found gone, moved or changed asks its source's sync."""
    outcome = result.state if isinstance(result, Fresh) else result.reason
    metrics.record_live_verify(kind=item.kind, outcome=outcome)
    if src is not None and isinstance(result, Fresh) and result.changed:
        _ask_sync(src)
    return result


def _ask_sync(src: KnowledgeSource) -> None:
    """Ask for `src`'s sync once within `FRESH_SYNC_SPACING_S`, after the reply: the read
    never waits on it."""
    key = (src.org, src.source_id)
    if key in _SYNC_ASKED:
        return
    _SYNC_ASKED.put(key, True)
    background.create_deferred_task(_request_sync(src), name="live-fresh-sync")


async def _request_sync(src: KnowledgeSource) -> None:
    from server.knowledge.app import source_push

    set_query_tag("live.fresh.sync")
    try:
        await source_push.ask_sync(src)
    except Exception as e:  # noqa: BLE001 — a sync request never fails the read
        log.warning("fresh read: the sync request failed: %s", type(e).__name__)
