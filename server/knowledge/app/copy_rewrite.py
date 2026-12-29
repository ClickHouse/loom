"""A source's stored copy written again from its stored row through the write path, as
the sync writes it: what a key rewrite (`item_derive`) and a re-strip (`boilerplate`)
both write, the reason a failed one counts under, and which failures a later try may
pass."""

from __future__ import annotations

import contextlib
from typing import Any

from server.core.ch_errors import retry_may_pass
from server.core.errors import LoomServerError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import writes
from server.knowledge.domain import access_list, failures
from server.knowledge.domain.discussion import TurnMap, discussion_kind
from server.knowledge.domain.hidden_text import HiddenMarks
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved


async def rewrite(
    row: DocumentRow,
    *,
    content: str,
    description: str,
    metadata: dict[str, Any],
    hidden: HiddenMarks | None = None,
    turn_map: TurnMap | None = None,
) -> bool:
    """Write `row` again with `content`, `description` and `metadata` over the version
    read, as the sync writes it: its title, tags and access list kept, its review route
    the sync's, a discussion's copy embedded on the discussion path, its stored vectors
    reused. It is stamped `imported`, as the sync's writes declare, and is an internal
    rewrite: one that changes the copy's text, or is over a copy that stores no class
    Loom knows, stores `imported`, and one that keeps the text keeps the class the copy
    stores (`writes._stored_class`). `hidden` and `turn_map` are on `content`; None carries
    the head's when the text is the same. A write whose publication waits is committed:
    the publication worker publishes it. Whether it landed: False when another write
    moved the head since the read, which derived the copy. Raises as the write path
    raises otherwise (`ch_errors.store_wide`, `passes_later` and `refusal` classify
    it)."""
    request = KnowledgeUpsertInput(
        org=row.org,
        namespace=row.namespace,
        source_uri=row.source_uri,
        content=content,
        title=row.title,
        description=description,
        tags=list(row.tags),
        metadata=metadata,
        source_class="imported",  # as the sync's writes declare
    )
    try:
        with contextlib.suppress(PublicationPending):
            await writes.handle_knowledge_upsert(
                request,
                read_version=row.version,
                permissions=access_list.from_json(row.access_json),
                duplicate_hints=False,
                review_route="internal:source-sync",
                hidden=hidden,
                turn_map=turn_map,
                embed_path="discussion" if discussion_kind(metadata) else "sync",
                rewrite=True,
            )
    except HeadMoved:
        return False
    return True


def passes_later(e: BaseException) -> bool:
    """Whether a rewrite's failure may pass at a later try rather than refuse the copy's
    text: the store unable to answer now (`retry_may_pass`, a statement past its deadline
    included), or a failure that names a dependency (`failures.dependency_of`: the
    embedder, the legal holds, Postgres). The re-strip charges every such failure to the
    copy unless the dependency it names is confirmed down (`boilerplate.restrip`). A
    refusal only an operator's fix ends, such as a provider's or a migration not
    applied, is charged to the copy, as a sync charges it to its item."""
    return retry_may_pass(e) or failures.dependency_of(e) is not None


def refusal(e: Exception) -> str:
    """The reason an item's failed rewrite or derive counts under: the write's own
    (`too_large`), its error code (`checks_required`, `backend_timeout`), or the error's
    type."""
    if isinstance(e, LoomServerError):
        return str(e.extra.get("reason") or e.code.lower())
    return type(e).__name__
