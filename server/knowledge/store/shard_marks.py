"""The joined reads of `document_open_marks` (`server/knowledge/store/document_marks.py`) on
content namespaces' shards, each answering as main's does under the Postgres authority: the
open marks of some documents, read by key beside each document's newest landed head
(`shard_tables`). No op, worker, boot step or CLI command calls them until the content
tier's switch routes those reads here.

A shard's copy of an episode carries the label of the document version it describes and
`withheld`, as main's does (docs/architecture/content-shards.md#the-tables), so a read that
serves a reader keeps a derived shadow's open row only when the reader's label condition
admits its episode (`shard_reads.served_open_term`), and a target's rows whole, as main's
`document_marks.served_open_rows` does. `open_of_documents`, which serves a write's plan,
reads every row, as main's does.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.domain.marks import Mark
from server.knowledge.store import shard_tables
from server.knowledge.store.document_marks import OpenRead, mark_of
from server.knowledge.store.shard_reads import served_open_term
from server.knowledge.store.shard_tables import Joined

_TABLE = "document_open_marks"
# An open row's columns as `document_marks.mark_of` reads them, a sealed one by its stored
# name, with the flags a read serves.
_COLUMNS = (
    "source_uri",
    "section_key",
    "cause",
    "mark_id",
    "agent",
    "user_id",
    "session_id",
    "section_path_enc",
    "repo_ids",
    "code_namespaces",
    "worst_state",
    "demotes",
    "sorts_last",
    "first_commit",
    "latest_commit",
    "latest_commit_author",
    "section_sha256",
    "parts_enc",
    "opened_at",
    "changed_at",
    "tombstoned_at",
    "version",
)


async def _open_rows(
    org: str,
    docs: Sequence[tuple[str, str]],
    served: tuple[LabelScope, Sequence[str]] | None = None,
) -> list[Joined]:
    """The open rows of `docs`, read by key, of documents whose newest landed head is live
    or deleted, as main reads them whatever their document's state; with `served`, a label
    scope and the derived shadows among `docs`, a shadow's only where the scope admits its
    episode."""
    params: dict[str, Any] = {}
    rows, head = shard_tables.at_keys(params, docs)
    matched = ""
    if served is not None:
        scope, shadows = served
        matched = " AND " + served_open_term(scope, shadows, params, within=rows, rows="t")
    return await shard_tables.joined(
        org,
        sorted({ns for ns, _ in docs}),
        _TABLE,
        _COLUMNS,
        where=" AND tombstoned_at IS NULL" + rows,
        head_where=head,
        matched=matched,
        params=params,
        deleted=True,
    )


def _mark(r: Joined) -> Mark:
    """The mark an open row holds, its enums and id as text."""
    return mark_of(
        {
            **r.row,
            "namespace": r.entry.namespace,
            "cause": str(r.row["cause"]),
            "mark_id": str(r.row["mark_id"]),
        }
    )


async def open_reads(
    org: str, docs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], list[OpenRead]]:
    """`document_marks.open_reads`: (namespace, source_uri) -> the open marks of each of
    `docs` the request may read, with their stored flags, read by key: a derived shadow's
    open row only when the request's label condition admits its episode
    (`served_open_term`), a target's whole. The request's store figures are held back as
    main's read holds them back: by the scope and the org with a shadow among `docs`
    (`request_work.withhold_store_parts_under`), else where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    served = None
    if shadows := sorted({ns for ns, _ in wanted if naming.is_shadow(ns)}):
        scope = await label_scope.scope(org, [naming.target_of(ns) for ns in shadows])
        await request_work.withhold_store_parts_under(org, scope)
        served = (scope, shadows)
    else:
        await request_work.withhold_store_parts_in(org)
    out: dict[tuple[str, str], list[OpenRead]] = defaultdict(list)
    for r in await _open_rows(org, wanted, served):
        read = OpenRead(
            _mark(r), str(r.row["worst_state"]), bool(r.row["demotes"]), bool(r.row["sorts_last"])
        )
        out[r.entry.namespace, str(r.row["source_uri"])].append(read)
    return dict(out)


async def open_of_documents(
    org: str, docs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], list[Mark]]:
    """`document_marks.open_of_documents`: (namespace, source_uri) -> the open marks of each
    of `docs`, read by key."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    out: dict[tuple[str, str], list[Mark]] = defaultdict(list)
    for r in await _open_rows(org, wanted):
        out[r.entry.namespace, str(r.row["source_uri"])].append(_mark(r))
    return dict(out)


__all__ = ["open_of_documents", "open_reads"]
