"""`knowledge.source.held`: a namespace admin's list of the values a source's documents
hold aside (`loom.knowledge_held_items`), and the release or the purge of one.

A release stores the person's decision first, then rewrites the document's head with the
value where each placeholder stood: the screen of that write reads the decision and keeps
the value, so the text is cut and embedded as any other. A purge stores the decision with
no sealed value, rewrites the head with the value's mask, and deletes the document's
versions below that rewrite and the older versions of the value's row. A rewrite that
loses a race to another write leaves the decision to the document's next write.

On a mirrored source the namespace is an access mirror: the list, a release and a purge
admit only the documents the admin may read, and a check that cannot run refuses."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Literal

from server.core import governance_journal
from server.core.cursor_envelope import filters_digest, is_text, pack, unpack
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.core.pg_lease import PublicationPending
from server.core.secrets_at_rest import unseal
from server.knowledge.api.models_held import (
    HELD_LIST_MAX,
    HeldItemOut,
    KnowledgeSourceHeldInput,
    KnowledgeSourceHeldOutput,
)
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import (
    copy_freshness,
    discussion_reads,
    removal_audit,
    screening,
    source_access,
    source_documents,
    speaker_documents,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import access_list, hidden_text, screen
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS, KnowledgeSource
from server.knowledge.store import document_purge, held_items
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.llm import customer
from server.memory.app.provenance import writer_actor
from server.observability import audit, metrics

AUDIT_EVENT: Final = "knowledge.source.held"
# The writer of a rewrite of a document no source owns.
REWRITE_ACTOR: Final = "process:held-values"
RELEASE_ROUTE: Final = "internal:held-release"
PURGE_ROUTE: Final = "internal:held-purge"
PURGE_CAUSE: Final = "held_purge"
# A list reads one row past a page, so it knows whether another follows.
_PAGE: Final = HELD_LIST_MAX + 1
# not a setting: the longest text read as a cursor; an issued one is an address and a key
_MAX_CURSOR_CHARS: Final = 1024
_CURSOR_FIELDS: Final = {"uri": is_text, "key": is_text}


async def handle_knowledge_source_held(
    input: KnowledgeSourceHeldInput,
) -> KnowledgeSourceHeldOutput:
    src = await source_ops._source_or_404(input.org, input.namespace, input.name)
    await screening.require_open()
    if input.action == "list":
        return await _list(src, input.cursor)
    if not input.item_id:
        raise ValidationError(
            f"Send the item_id of the held item to {input.action}, from a list answer.",
            reason="item_id_missing",
        )
    row = await _admitted_item(src, input.item_id)
    if input.confirm != input.item_id:
        raise await _confirm_required(src, row, input.action)
    actor = writer_actor()
    out = await (_release if input.action == "release" else _purge)(src, row, actor)
    await audit.emit(
        AUDIT_EVENT,
        org=src.org,
        namespace=src.namespace,
        actor=actor,
        subject=held_audit_subject(input, out),
    )
    return out


def held_audit_subject(
    input: KnowledgeSourceHeldInput, out: KnowledgeSourceHeldOutput
) -> dict[str, Any]:
    """The audit subject of a confirmed release or purge: never the value or a title."""
    return {
        "source": input.name,
        "action": input.action,
        "item_id": input.item_id,
        "state": out.state,
        "revision": out.revision,
    }


# ======================================================================================
# List
# ======================================================================================


async def _list(src: KnowledgeSource, cursor: str) -> KnowledgeSourceHeldOutput:
    """Up to HELD_LIST_MAX held items of the documents' live revisions in key order after
    `cursor`. A row of an older revision is left out (the document's next write carries or
    retires it), and on a mirrored source a row of a document the admin may not read, with
    no count. Pages of rows are read until a page fills or the rows end, so `next_cursor`
    names the last item listed, never a row left out."""
    home = _home(src)
    if not home:
        return KnowledgeSourceHeldOutput()
    digest = _digest(src)
    after = _after(cursor, digest) if cursor else ("", "")
    plan = await _plan(src)
    found: list[tuple[tuple[str, str], HeldItemOut]] = []
    while True:
        rows = await held_items.listed(src.org, home, src.name, after, limit=_PAGE)
        found += await _listable(src, plan, home, rows)
        if len(found) > HELD_LIST_MAX:
            (uri, key), _ = found[HELD_LIST_MAX - 1]
            return KnowledgeSourceHeldOutput(
                items=[item for _, item in found[:HELD_LIST_MAX]],
                next_cursor=pack({"uri": uri, "key": key}, digest),
            )
        if len(rows) < _PAGE:
            return KnowledgeSourceHeldOutput(items=[item for _, item in found])
        after = (str(rows[-1]["source_uri"]), str(rows[-1]["match_hmac"]))


async def _listable(
    src: KnowledgeSource, plan: ReadPlan | None, home: str, rows: Sequence[dict[str, Any]]
) -> list[tuple[tuple[str, str], HeldItemOut]]:
    """The rows of `rows` at their document's live revision that the admin may read, each
    with its position; one head read per page, and one admission check on a mirror. A
    copy a read withholds (`copy_freshness`) is left out as a document that holds none."""
    uris = await copy_freshness.served(src.org, home, sorted({str(r["source_uri"]) for r in rows}))
    heads = await documents_repo.head_labels(src.org, home, uris) if uris else {}
    readable = await _readable(src, plan, home, sorted(heads))
    out: list[tuple[tuple[str, str], HeldItemOut]] = []
    for r in rows:
        uri = str(r["source_uri"])
        head = heads.get(uri)
        if head is None or uri not in readable or int(head["revision"]) != int(r["revision"]):
            continue
        item = HeldItemOut(
            item_id=str(r["item_id"]),
            source_uri=uri,
            title=str(head.get("title") or ""),
            kind=str(r["kind"]),
            revision=int(r["revision"]),
            chunk_idx=int(r["chunk_idx"]),
            preview=str(r["preview"]),
            held_at=r["held_at"],
        )
        out.append(((uri, str(r["match_hmac"])), item))
    return out


def _digest(src: KnowledgeSource) -> str:
    return filters_digest({"org": src.org, "namespace": src.namespace, "name": src.name})


def _after(cursor: str, digest: str) -> tuple[str, str]:
    fields = unpack(
        cursor, _CURSOR_FIELDS, digest, _MAX_CURSOR_CHARS, position="an address and a key"
    )
    return str(fields["uri"]), str(fields["key"])


# ======================================================================================
# Where the items live, and who may read them
# ======================================================================================


def _home(src: KnowledgeSource) -> str:
    """The namespace the source's documents and their held rows live in: its own, or a
    mirrored source's mirror; '' for a source that holds no copy."""
    return domain.home(src)[0] if domain.has_home(src) else ""


async def _plan(src: KnowledgeSource) -> ReadPlan | None:
    """A mirrored source's read plan for the caller; None for a namespace source, whose
    documents every reader of the namespace reads."""
    if src.access != domain.MIRRORED_ACCESS:
        return None
    return await source_access.prepare(src.org, [src.namespace])


async def _readable(
    src: KnowledgeSource, plan: ReadPlan | None, home: str, uris: Sequence[str]
) -> set[str]:
    """The addresses among `uris` the caller may read now. On a mirror, a check that
    could not run refuses: nothing is listed or changed on an unverified read."""
    if plan is None:
        return set(uris)
    if not uris:
        return set()
    admitted = await source_documents.admitted_copies(
        plan, src.namespace, [(home, uri) for uri in uris]
    )
    if plan.failed or plan.unread:
        raise OverloadedError(
            "The readers of the source's documents could not be checked, so nothing was "
            "listed or changed. Send the call again.",
            retry_after_s=30,
        )
    return {str(a.candidate["source_uri"]) for a in admitted}


async def _admitted_item(src: KnowledgeSource, item_id: str) -> dict[str, Any]:
    """The source's held row `item_id` names, with its `version`, once the caller may
    read its document; an unknown id, one of a copy a read withholds and one of a
    document the caller may not read answer alike."""
    home = _home(src)
    row = await held_items.item(src.org, home, src.name, item_id) if home else None
    if (
        row is None
        or await copy_freshness.hidden(src.org, home, str(row["source_uri"]))
        or not await _readable(src, await _plan(src), home, [row["source_uri"]])
    ):
        raise NotFoundError(f"No held item {item_id} in source {domain.shown(src.name)}.")
    return row


async def _confirm_required(
    src: KnowledgeSource, row: dict[str, Any], action: str
) -> ValidationError:
    """The refusal of an unconfirmed release or purge: what the call would act on, never
    the value."""
    uri = str(row["source_uri"])
    head = (await documents_repo.head_labels(src.org, _home(src), [uri])).get(uri) or {}
    after = " Earlier versions of this document are deleted for good." if action == "purge" else ""
    return ValidationError(
        f"Confirm the {action} of this held value: send confirm={row['item_id']}.{after}",
        code="CONFIRM_REQUIRED",
        source=src.name,
        document=str(head.get("title") or ""),
        source_uri=uri,
        kind=str(row["kind"]),
        held_at=row["held_at"].isoformat(),
        action=action,
    )


# ======================================================================================
# Release and purge
# ======================================================================================


async def _release(
    src: KnowledgeSource, row: dict[str, Any], actor: str
) -> KnowledgeSourceHeldOutput:
    """Store `released`, then put the value back into the head of the revision the row
    describes. A repeat answers the stored state."""
    if row["state"] == "released":
        return _answer(row, "released")
    if row["state"] == "purged":
        raise ValidationError(
            "This item was purged; nothing can be released.", reason="held_item_purged"
        )
    value = unseal(screening.HELD_SPAN_PURPOSE, str(row["sealed_span"]))
    if not value:
        raise _sealing_unavailable()
    await held_items.insert_held(
        [held_items.decided(_stored(row), "released", actor=actor, at=naive_utc_now())]
    )
    head = await _head(src.org, str(row["namespace"]), str(row["source_uri"]))
    edits = _edits(head, row, value)
    rewritten, revision = False, 0
    if head is not None and edits is not None:
        rewritten, revision = await _rewrite(head, edits, route=RELEASE_ROUTE, carry_original=True)
    metrics.record_secrets("released")
    return _answer(row, "released", rewritten=rewritten, revision=revision)


async def _purge(
    src: KnowledgeSource, row: dict[str, Any], actor: str
) -> KnowledgeSourceHeldOutput:
    """Store `purged` with no sealed value or preview, rewrite the head with the value's
    mask, then delete the document's versions below that rewrite and the older versions
    of the value's row, a removal the governance journal records first. The document's
    released and purged rows are carried to the rewrite's revision before, so the
    versions' purge keeps every decision. A repeat finishes what an interrupted purge
    left."""
    if row["state"] == "released":
        raise ValidationError(
            "This item was released: its value is in the document's text. Edit or delete "
            "the document instead.",
            reason="held_item_released",
        )
    org, ns, uri = src.org, str(row["namespace"]), str(row["source_uri"])
    newest = int(row["version"])
    if row["state"] != "purged":
        decided = held_items.decided(
            _stored(row), "purged", actor=actor, at=naive_utc_now(), sealed_span="", preview=""
        )
        newest = await held_items.insert_held([decided])
    head = await _head(org, ns, uri)
    edits = _edits(head, row, screen.mask(str(row["kind"])))
    rewritten, revision = False, 0
    if head is not None and edits is not None:
        rewritten, revision = await _rewrite(head, edits, route=PURGE_ROUTE, carry_original=False)
    if not revision and head is not None:
        revision = head.revision
    async with governance_journal.removal(
        "knowledge.source.held",
        org=org,
        namespace=ns,
        body={"addresses": [address_sha256(uri)], "item_id": row["item_id"], "below": revision},
        actor=actor,
    ):
        if revision:
            carried = await held_items.decided_below(org, ns, uri, revision)
            newest = (
                await held_items.insert_held(
                    [{**r, "revision": revision, "char_starts": []} for r in carried]
                )
                or newest
            )
            done = await document_purge.purge_documents(
                org, ns, [uri], below_revision={uri: revision}, vectors="now"
            )
            await removal_audit.audit_removed(
                [_removed(org, ns, u, src.name) for u in done.done],
                event_type=removal_audit.PURGED,
                pass_id=str(row["item_id"]),
                actor=actor,
            )
        await held_items.drop_superseded(org, ns, uri, str(row["match_hmac"]), newest)
    metrics.record_secrets("purged")
    return _answer(row, "purged", rewritten=rewritten, revision=revision)


def _answer(
    row: dict[str, Any],
    state: Literal["released", "purged"],
    *,
    rewritten: bool = False,
    revision: int = 0,
) -> KnowledgeSourceHeldOutput:
    return KnowledgeSourceHeldOutput(
        item_id=str(row["item_id"]), state=state, rewritten=rewritten, revision=revision
    )


def _stored(row: dict[str, Any]) -> dict[str, Any]:
    """The row's columns as a new version stores them: all but `version`."""
    return {k: v for k, v in row.items() if k != "version"}


def _sealing_unavailable() -> BackendUnavailableError:
    """A configuration fault, not a busy store: resending cannot pass, so the refusal
    carries no retry hint."""
    err = BackendUnavailableError(
        "Held values cannot be opened: the secret they were sealed under is not set on "
        "this server. An operator fixes this in the deployment's settings; nothing was "
        "written.",
        reason="sealing_unavailable",
        retryable=False,
    )
    err.extra.pop("retry_after_s", None)
    return err


def _removed(org: str, ns: str, uri: str, source_name: str) -> removal_audit.RemovedRow:
    return removal_audit.RemovedRow(
        org=org,
        namespace=ns,
        source_uri=uri,
        item_type="",
        item_time=None,
        cause=PURGE_CAUSE,
        source_name=source_name,
        mechanism=PURGE_CAUSE,
        older_versions=True,
    )


async def _head(org: str, ns: str, uri: str) -> DocumentRow | None:
    """The document's live head, seeing the caller's own writes."""
    # not served: the head is rewritten through the document funnel, which keeps its marks
    rows = await documents_repo.get_many_by_uris(org, ns, [uri], own_write=True)
    return rows[0] if rows else None


def _edits(head: DocumentRow | None, row: dict[str, Any], replacement: str) -> screen.Edits | None:
    """`replacement` at each placeholder of the row's value in the head, when the head is
    the revision the row describes and holds them; None otherwise, and the document's next
    write applies the decision."""
    if head is None or head.revision != int(row["revision"]):
        return None
    places = screen.placeholders(head.content).get(str(row["placeholder_ref"]))
    if not places:
        return None
    return screen.Edits(tuple(screen.Edit(s, e, replacement) for s, e in sorted(places)))


async def _rewrite(
    head: DocumentRow, edits: screen.Edits, *, route: str, carry_original: bool
) -> tuple[bool, int]:
    """`head` with `edits`, stored as its next revision through the document funnel as
    the writer it had when a source owns it, else as REWRITE_ACTOR, checked against the
    version read, so a write since is never overwritten. Its turn map and hidden passages
    move with the edits. (True, the new revision) once stored or committed; (False, 0)
    when another write won."""
    org, ns, uri = head.org, head.namespace, head.source_uri
    content = edits.apply(head.content)
    maps = await discussion_reads.turn_maps(org, ns, [(uri, head.revision)])
    turn_map = maps.get((uri, head.revision))
    marks = hidden_text.stored(head.content, head.hidden_json, head.hidden_checked)
    body = KnowledgeUpsertInput(
        org=org,
        namespace=ns,
        source_uri=uri,
        content=content,
        title=head.title,
        description=head.description,
        tags=list(head.tags),
        metadata=domain.json_object(head.metadata),
        agent=head.agent,
        session_id=head.session_id,
        source_class=head.source_class or None,
    )
    stamp = {
        "agent": head.agent or "-",
        "user_id": head.user_id or "-",
        "session_id": head.session_id or "-",
        "actor": head.actor if head.actor in SOURCE_METADATA_OWNERS else REWRITE_ACTOR,
        "source_class": head.source_class or "asserted",
    }
    try:
        with speaker_documents.as_writer(stamp["actor"]), customer.for_org(org, namespace=ns):
            out = await writes.handle_knowledge_upsert(
                body,
                stamp=stamp,
                carry_original=carry_original,
                turn_map=edits.turn_map(turn_map) if turn_map is not None else None,
                hidden=(
                    hidden_text.HiddenMarks(edits.spans(marks.spans, content), marks.checked)
                    if marks is not None
                    else None
                ),
                read_version=head.version,
                permissions=access_list.from_json(head.access_json),
                duplicate_hints=False,
                review_route=route,
                # Under its source's screen, which reads the stored decision.
                rewrite=True,
            )
    except HeadMoved:
        return False, 0
    except PublicationPending:
        return True, head.revision + 1  # committed; the worker publishes it
    if not out.written:
        return False, 0
    return True, int(out.revision or head.revision + 1)
