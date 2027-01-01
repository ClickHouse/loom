"""The code drafter's writes and reads of the knowledge plane: a document drafted from
code is stored only through `write_code_draft`, which holds it as a draft for any caller
(route `internal:code_draft`), and what to write is decided from `code_draft_states`,
`refuse_unjudged`, `refuse_protected` and `refuse_held`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from server.core import label_scope
from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import document_rules, writes
from server.knowledge.app import drafts as drafts_app
from server.knowledge.domain import code_doc_meta, document_review, drafts
from server.knowledge.domain.code_doc_meta import CodeDocMeta
from server.knowledge.domain.drafts import DraftRow, Live
from server.knowledge.store import document_drafts as draft_store
from server.knowledge.store import documents as documents_repo

# The first migration merged after this reader: a replica whose build holds it reads a
# code draft of a new address as open (rolling upgrades, "Drafts from code"). The highest
# migration on origin/main at merge, plus one; tests/unit/test_code_draft_reader_migration.py.
CODE_DRAFT_READER_MIGRATION: Final = 252

ROUTE: Final = "internal:code_draft"

# The most addresses `purpose_lines` reads a call: an index page's modules.
PURPOSE_LINES_MAX: Final = 500  # not a setting: equals draft_doc.INDEX_MODULES_MAX

CodeDraftOutcome = Literal["draft", "unchanged", "conflict"]


@dataclass(frozen=True, slots=True)
class Rejection:
    by: str  # decided_by, the person's actor
    at: datetime  # decided_at, UTC
    note: str  # the reject note
    digest: str  # the rejected draft's CodeDocMeta.digest; "" when its metadata is malformed


# An address as the requester is served it (`_state`): its drafts and live document as
# `knowledge.get` serves them, and the requester's own drafts, which its write judges
# whether or not it is served them, as it answers its own last decision
# (`drafts.DraftBatch.store`).
@dataclass(frozen=True, slots=True)
class CodeDraftState:
    source_uri: str
    open_digests: frozenset[str]  # digests of the effective-open code drafts served or own
    own_open: DraftRow | None  # the requester's newest effective-open code draft
    waiting: DraftRow | None  # the newest effective-open code draft served
    live_revision: int  # 0 when nothing is live
    live_meta: CodeDocMeta | None  # the live document's `loom_code_doc`
    live_is_drafted: bool  # the live text is the text last drafted (its hash is the meta's)
    rejected: Rejection | None  # the newest decided code draft served or own, if rejected


@dataclass(frozen=True, slots=True)
class PurposeLine:
    """A module's line on an index page (`purpose_lines`)."""

    text: str  # its first purpose sentence; "" when its draft or document states none
    # The class `text` is read by, which joins the class of the page that prints it: the
    # one stored on the caller's own open draft that records a model wrote its purpose
    # ("" for a row that stores none, read as copied text), `UNPROVEN_CLASS` for any
    # other row; "" with no text.
    source_class: str


# A module that is drafted and whose line prints no purpose.
NO_PURPOSE: Final = PurposeLine("", "")
# The class a purpose is read by when the row that states it does not prove a model
# wrote it for the caller: an open draft of another actor, whose agent name a request can
# send; a live document, whose metadata a later write that keeps its text and its author
# can change; and the caller's own open draft that records its purpose as quoted from
# a docstring or a README paragraph or records no origin (`CodeDocMeta.purpose_from`).
# The page that prints it is stored as copied text, so a read fences it.
UNPROVEN_CLASS: Final = "imported"


@dataclass(frozen=True, slots=True)
class CodeDraftResult:
    outcome: CodeDraftOutcome
    draft_id: str  # "" with no draft
    content_sha256: str
    base_revision: int
    review_url: str  # where a person reviews the draft; "" with no draft


async def write_code_draft(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    title: str,
    content: str,
    tags: list[str],
    metadata: dict[str, Any],
    change_note: str,
    source_class: str,
    expected_draft_sha256: str | None,
) -> CodeDraftResult:
    """Hold the text as a draft the caller requested and the code drafter wrote
    (`drafts.CODE_DRAFT_AGENT`, author kind `agent`), the first version too: only a person
    publishes it. `source_class` is the class it is stored with: `derived`, or the copied
    class (`imported`, `external`) of text it quotes. The document published from it
    stores that class too. A publish that leaves a live document's text as it is keeps
    that document's author, and its class unless the draft's or the document's is a
    copied one: the document then stores the stricter of the two
    (`writes._stored_class`). The shared limits count it on the caller (DraftLimitError
    409). It is written under the caller's label scope of the target, as a labelled write
    is (`writes._write_labelled`), so it judges the document at the address as the
    caller is served it: an agent's write on a protected document it is served, or under
    a protected prefix, is refused (423), as for any write. A document the caller is not
    served is decided over as none, its protection too: the draft is held as at an
    address that holds nothing and answers nothing of that document, and a live one is
    removed under the claim before the draft is written, unannounced, refused 422
    `row_key_held` where a legal hold covers it. Rejecting the draft does not bring it
    back. A scope that cannot tell the documents the caller reads from those it does not
    refuses the write before any row is read (`writes.refuse_unjudged`, 503
    `label_state_unavailable`); one that reads the target's shadow short then judges the
    sets of the documents at the address by their ids (`writes.write_scope`), so a
    document under the shadow's name there that the caller reads is not recorded for the
    draft's publish to remove (`DraftRow.beside_version`). The write reads the target's
    holds first whatever the address holds, as a labelled write reads them, so a document
    the caller is not served costs no statement an empty address does not."""
    scope = await writes.write_scope(org, namespace, [source_uri])
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=namespace,
            source_uri=source_uri,
            title=title,
            content=content,
            tags=tags,
            metadata=metadata,
            change_note=change_note,
            source_class=source_class,
            # A model wrote the text, whoever asked for it.
            author_kind="agent",
            expected_draft_sha256=expected_draft_sha256,
        ),
        review_route=ROUTE,
        drafted_by=drafts.CODE_DRAFT_AGENT,
        duplicate_hints=False,
        scope=scope,
    )
    # The route never publishes (tests/unit/test_document_review_routes.py). A broken
    # `decide` is reported here, after the revision it published is live.
    if out.outcome not in ("draft", "unchanged", "conflict"):
        raise AssertionError(f"{ROUTE} answered {out.outcome} for {source_uri}")
    return CodeDraftResult(
        outcome=out.outcome,
        draft_id=out.draft_id,
        content_sha256=out.content_sha256,
        base_revision=out.revision or 0,
        review_url=(
            drafts_app.review_link(namespace, source_uri, out.draft_id) if out.draft_id else ""
        ),
    )


async def refuse_unjudged(org: str, namespace: str) -> None:
    """Raise the refusal `write_code_draft` answers on the caller's label scope of the
    target alone (`writes.write_scope`), before anything else of a call is read and before
    any model is asked: the label state of the target went unread or could not be
    verified, or the org holds more removals than `label_removals_max`
    (`writes.refuse_unjudged`), so the scope may hide a document the caller reads, which
    the write would remove as one it is not served. 503 `label_state_unavailable` for
    every address alike, whoever calls. A shadow read short is judged at each address
    (`judge_address`, `write_code_draft`)."""
    await writes.write_scope(org, namespace)


async def judge_address(org: str, namespace: str, source_uri: str) -> None:
    """Raise, before any model is asked for `source_uri`, the refusal `write_code_draft`
    answers there on the caller's label scope and the label sets at the address alone
    (`writes.write_scope`): where the scope reads the target's shadow short, the sets of
    the documents at the address could not be read by their ids (503
    `label_state_unavailable`, `retryable`) or pass the item bounds (`LabelSetsPastBound`,
    not `retryable`). What it judges serves the rest of the address's block
    (`one_address`), so the write's own judgement there reads nothing more."""
    await writes.write_scope(org, namespace, [source_uri])


def one_address() -> AbstractContextManager[None]:
    """A block in which what is judged at one address (`judge_address`,
    `write_code_draft`) serves that address alone (`writes.addresses_in_block`): the
    call's reads of the next address take the caller's own scope, and the next address's
    judgement counts the sets there alone toward the item bounds."""
    return writes.addresses_in_block()


async def refuse_protected(org: str, namespace: str, source_uri: str) -> None:
    """Raise the 423 `write_code_draft` would answer the caller at `source_uri`, an agent on
    a protected document or under a protected prefix, before any text is made for it: the
    protection does not depend on the text. The address's newest row is judged as the
    write judges it, under the caller's label scope of the target (`writes.decided_head`):
    one the caller is not served, and a tombstone a labelled write left when it moved the
    document into the derived shadow under a set the caller does not read, are judged as
    no document, so a protection either carries refuses nothing and names nothing, as the
    write holds the draft there as at an address that holds nothing. The request holds its
    store figures back by that scope before the read (`documents.judged_scope`). A person
    passes with no read."""
    actor = document_rules.review_actor()
    if document_review.is_person(actor):
        return
    scope = await documents_repo.judged_scope(org, namespace)
    # not served: the prior row a protection refusal judges; no text leaves it
    read = await documents_repo.get_one(org, namespace, source_uri, include_superseded=True)
    prior = (await writes.decided_head(org, namespace, source_uri, read, scope)).seen
    await document_rules.judge(
        ROUTE, org=org, namespace=namespace, uri=source_uri, actor=actor, prior=prior
    )


async def refuse_held(org: str, namespace: str, source_uri: str) -> None:
    """Raise the 422 `row_key_held` `write_code_draft` would answer the caller at
    `source_uri` before any text is made for it, as `refuse_protected` raises the 423: the
    live document there is one the caller is not served, which the draft removes whatever
    its text, and a hold of the target covers it (`writes.refuse_unserved_held`). A caller
    whose label scope leaves out no row of the namespace is served that document and
    reads nothing; any other reads the address's live document and the target's holds
    whatever they hold, after the request holds its store figures back by that scope
    (`documents.judged_scope`)."""
    scope = await documents_repo.judged_scope(org, namespace)
    if scope.leaves_out(namespace):
        await writes.refuse_unserved_held(org, namespace, source_uri, scope)


async def code_draft_states(
    org: str, namespace: str, source_uris: Sequence[str], *, requester: str
) -> dict[str, CodeDraftState]:
    """For each address: its open code drafts' digests, the `requester`'s own open one, the
    newest waiting one, the live document's revision and code metadata, whether its live
    text is the drafted text, and the newest decided code draft when it was rejected, as
    the requester is served them (`_state`). Three reads whatever the count, each seeing
    the caller's own writes: the drafts of the keep window, the live documents, and the
    addresses whose newest row, a deleted one included, the requester's label condition
    leaves out (`documents.label_hidden`, no read while it leaves no row of the namespace
    out). The first two take every row at an address whatever label columns it carries,
    so the request holds its store figures back by the target's scope and the org before
    them (`documents.judged_scope`)."""
    since = naive_utc_now_ms() - timedelta(days=drafts.DRAFT_KEEP_DAYS)
    scope = await documents_repo.judged_scope(org, namespace)
    uris = list(source_uris)
    with own_write_reads():
        rows, heads, hidden = await asyncio.gather(
            draft_store.of_documents(org, namespace, source_uris, since=since),
            drafts_app.live_heads(org, namespace, source_uris),
            documents_repo.label_hidden(org, namespace, uris, own_write=True, scope=scope),
        )
    by_uri: dict[str, list[DraftRow]] = {}
    for r in rows:  # newest first, as read
        if drafts.drafted_from(r) == "code":
            by_uri.setdefault(r.source_uri, []).append(r)
    return {
        uri: _state(
            uri,
            by_uri.get(uri, []),
            None if uri in hidden else heads.get(uri),
            requester,
            None if uri in hidden else scope,
        )
        for uri in source_uris
    }


async def purpose_lines(
    org: str, namespace: str, source_uris: Sequence[str], *, requester: str
) -> dict[str, PurposeLine | None]:
    """Each address's purpose line for an index page: the newest effective-open code
    draft's, else the live document's ('' when it states none); None when the address has
    neither (not drafted yet). The text is the same for every caller, so every caller
    computes the same page. Its class is the row's own only for an open draft whose
    `actor` is `requester` (`write_code_draft` writes as the caller, read from its
    credential) and whose metadata records that a model wrote the purpose
    (`CodeDocMeta.purpose_from` is `model`), and `UNPROVEN_CLASS` for every other row: a
    purpose quoted from the repository, and one whose row records no origin. An address
    whose newest row the label condition leaves out (`documents.label_hidden`) reads as
    not drafted yet, none of its drafts read, as `knowledge.get` answers it, and a draft
    the caller is not served by its label (`drafts.label_served`) as none. Reads without
    text, at most PURPOSE_LINES_MAX addresses, each seeing the caller's own writes: a tree
    writes its index page in the call that drafted its last modules. The heads read takes
    every row at an address whatever label columns it carries, so the request holds its
    store figures back by the target's scope and the org before it
    (`documents.judged_scope`)."""
    uris = list(dict.fromkeys(source_uris))[:PURPOSE_LINES_MAX]
    if not uris:
        return {}
    since = naive_utc_now_ms() - timedelta(days=drafts.DRAFT_KEEP_DAYS)
    scope = await documents_repo.judged_scope(org, namespace)
    with own_write_reads():
        rows, heads, hidden = await asyncio.gather(
            draft_store.of_documents(org, namespace, uris, since=since),
            documents_repo.head_labels(org, namespace, uris),
            documents_repo.label_hidden(org, namespace, uris, scope=scope),
        )
    # A hidden address stays None: both loops skip an address already answered.
    lines: dict[str, PurposeLine | None] = dict.fromkeys(hidden)
    for r in rows:  # newest first, as read
        if r.source_uri in lines or drafts.drafted_from(r) != "code":
            continue
        head = heads.get(r.source_uri)
        live = Live(True, int(head.get("revision") or 0)) if head is not None else Live(False, 0)
        if not drafts.label_served(r, live, scope):
            continue  # a draft its label hides reads as none
        if drafts.effective_state(r, live) == "open" and (meta := _draft_meta(r)) is not None:
            own = r.actor == requester and meta.purpose_from == "model"
            lines[r.source_uri] = _purpose_line(meta, r.source_class if own else UNPROVEN_CLASS)
    for uri, head in heads.items():
        if uri not in lines:
            meta = code_doc_meta.meta_of(documents_repo.head_metadata(head))
            lines[uri] = _purpose_line(meta, UNPROVEN_CLASS)
    return {uri: lines.get(uri) for uri in uris}


def _purpose_line(meta: CodeDocMeta | None, source_class: str) -> PurposeLine:
    """The line of a row whose code metadata is `meta` (None when it holds none), its
    purpose read by `source_class`."""
    if meta is None or not meta.purpose:
        return NO_PURPOSE
    return PurposeLine(meta.purpose, source_class)


def _state(
    uri: str,
    rows: list[DraftRow],
    head: drafts_app.LiveHead | None,
    requester: str,
    scope: label_scope.LabelScope | None,
) -> CodeDraftState:
    """The address's state from its code drafts `rows`, newest first, and its live `head`,
    under the requester's label `scope`, None at an address whose newest row it leaves
    out: that address answers as one that holds nothing, its drafts and live document
    served to no one, as `knowledge.get` answers it, and as the write, under the same
    scope, decides over it (`write_code_draft`): its draft there builds on no revision.
    What is drafted and rejected comes from the drafts the requester is served
    (`drafts.label_served`), so a draft hidden from it neither answers the call
    `unchanged` nor skips it, and from its own, served or not: its write builds on its
    own open draft and answers its own last decision, so a rerun at the inputs of either
    writes nothing. The waiting draft, which the answer names, is one it is served."""
    live = head.live if head is not None else Live(False, 0)

    def served(r: DraftRow) -> bool:
        return scope is not None and drafts.label_served(r, live, scope)

    judged = [r for r in rows if r.actor == requester or served(r)]
    open_ = [r for r in judged if drafts.effective_state(r, live) == "open"]
    decided = [r for r in judged if r.state in ("published", "rejected")]
    last = max(decided, key=lambda r: r.decided_at or r.updated_at, default=None)
    meta = code_doc_meta.meta_of(head.metadata) if head is not None else None
    return CodeDraftState(
        source_uri=uri,
        open_digests=frozenset(m.digest for r in open_ if (m := _draft_meta(r)) is not None),
        own_open=next((r for r in open_ if r.actor == requester), None),
        waiting=next((r for r in open_ if served(r)), None),
        live_revision=live.revision,
        live_meta=meta,
        live_is_drafted=(
            head is not None and meta is not None and head.content_sha256 == meta.drafted_sha256
        ),
        rejected=_rejection(last) if last is not None and last.state == "rejected" else None,
    )


def _draft_meta(row: DraftRow) -> CodeDocMeta | None:
    return code_doc_meta.meta_of(json.loads(row.metadata or "{}"))


def _rejection(row: DraftRow) -> Rejection:
    meta = _draft_meta(row)
    return Rejection(
        by=row.decided_by,
        at=row.decided_at or row.updated_at,
        note=row.state_note,
        digest=meta.digest if meta is not None else "",
    )
