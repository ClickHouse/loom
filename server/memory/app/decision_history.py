"""A decision's history (docs/architecture/decision-lineage.md, A decision's history).

`versions` answers `memory.history`'s `decision_versions`: every version of a decision key
by said time, each with the sources that said it, who wrote it and whether it is the one
the decision serves now. It answers beside the page's rows and under the page's checks: a
key whose current row the page does not list, because the head check, the erasure fence
or the retention window hides it or the caller's history does not read its writer, has
none; a key deleted and written again lists the versions of its current life alone; a
version an expiry anonymized, or whose statement matches a deletion, serves no statement.
A source's title, address and link are served only to a caller who reads its namespace.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from server.core.datetimes import as_aware_utc
from server.core.past_time import bound_time
from server.knowledge.domain.addresses import canonical
from server.memory.api.models_temporal import DecisionVersionOut, LineageOut
from server.memory.app import decision_versions_read, past_time
from server.memory.app.decision_trust import CitedDocs, cited_documents
from server.memory.domain.decision_schema import DECISION_TAG
from server.memory.domain.decision_versions import EdgeRead, VersionRead
from server.memory.domain.lineage import Quote
from server.memory.domain.quote_turns import quote_link
from server.memory.store.history import HistoryVersion
from server.observability import degradations

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class DecisionHistory(NamedTuple):
    """A decision's versions as `memory.history` serves them, the memory id of the current
    life of its writer's key ('' with no version), and the record id and memory versions of
    each version whose statement is served: what a `high` decision audits."""

    memory_id: str
    versions: tuple[DecisionVersionOut, ...]
    stated: tuple[tuple[str, tuple[int, ...]], ...] = ()


NO_HISTORY: Final = DecisionHistory("", ())


async def versions(
    org: str,
    namespace: str,
    key: str,
    listed: Sequence[HistoryVersion],
    guard: past_time.HistoryGuard,
) -> DecisionHistory:
    """The versions of the decision at `key`, oldest said first, when the newest of the
    rows `listed` holds of the writer whose records they are is a decision row; `listed` is
    a `memory.history` first page's rows past its `guard`, newest first. A key several
    writers hold a decision at answers the decision of the newest such row. `NO_HISTORY`
    otherwise, and when the versions cannot be read (`decision_history: versions_unread`).
    A key deleted and written again has a new memory id and keeps the closed records of its
    earlier lives, which no version of its current life is: only the records written since
    its head's life began are listed, so a life a delete ended, or the retention window
    removed, lists none."""
    # Newest first, so a writer's first row is of its key's current life and names its id.
    newest: dict[tuple[str, str, str], HistoryVersion] = {}
    for r in listed:
        newest.setdefault((r.agent, r.user_id, r.session_id), r)
    shown = {writer: r.memory_id for writer, r in newest.items() if DECISION_TAG in r.tags}
    if not shown:
        return NO_HISTORY
    try:
        found = await decision_versions_read.versions(org, namespace, [key])
    except Exception as e:  # noqa: BLE001 — the versions degrade, never fail the history's rows
        degradations.partial("decision_history", "versions_unread", e)
        return NO_HISTORY
    # `shown` keeps the order of `listed`: the first writer holding versions wrote last.
    writer = next((w for w in shown if (namespace, *w, key) in found), None)
    if writer is None:
        return NO_HISTORY
    agent, user_id, session_id = writer
    read = found[(namespace, agent, user_id, session_id, key)]
    began = guard.life_began.get((agent, user_id, session_id, key))
    if began is None:
        return NO_HISTORY
    read = [v for v in read if as_aware_utc(v.ingested_at) >= began]
    if not read:
        return NO_HISTORY
    statements = [v.statement for v in read]
    refused, docs = await asyncio.gather(
        past_time.refused_texts(org, namespace, user_id, statements, erasure_only=False),
        _cited(org, namespace, read),
    )
    mark = guard.anonymized.get((agent, user_id, session_id, key))
    through = mark[0] if mark is not None else None
    served = [
        (v, "" if at in refused or _anonymized(v, through) else v.statement)
        for at, v in enumerate(read)
    ]
    return DecisionHistory(
        str(shown[writer]),
        tuple(_version_out(v, statement, docs) for v, statement in served),
        tuple((v.version_id, v.memory_versions) for v, statement in served if statement),
    )


def audit_subjects(
    key: str, history: DecisionHistory, audited: Collection[int]
) -> list[dict[str, Any]]:
    """The `memory.sensitive_read` subjects of the statements `history` serves beyond the
    row versions the page audited (`audited`): each memory version that holds a served
    statement, once, and a version that holds none by its record id."""
    named = {"memory_key": key, "memory_id": history.memory_id}
    seen = set(audited)
    out: list[dict[str, Any]] = []
    for version_id, memory_versions in history.stated:
        if not memory_versions:
            out.append({**named, "version_id": version_id})
        for m in memory_versions:
            if m not in seen:
                seen.add(m)
                out.append({**named, "version": m})
    return out


def _anonymized(v: VersionRead, through: int | None) -> bool:
    """Whether an expiry anonymized the version: every memory version holding its text is
    at or below the newest one anonymized, or, holding none, it was written before that."""
    if through is None:
        return False
    if v.memory_versions:
        return max(v.memory_versions) <= through
    return as_aware_utc(v.ingested_at) <= bound_time(through)


async def _cited(org: str, namespace: str, read: Iterable[VersionRead]) -> CitedDocs:
    """The documents the versions' served sources cite that the caller may read, with their
    facts; a folded source is never served, so it is not read. A failed facts read of a
    namespace leaves its sources their address and chat link, with no title or document
    link (`decision_trust: item_facts_unread`). Unread is unreadable: a failed read of the
    namespaces the caller reads serves no title, address or link for any source
    (`decision_history: source_reach_unread`)."""
    cited: dict[str, set[str]] = {}
    for v in read:
        for e in v.edges:
            if e.stance != "folded":
                cited.setdefault(e.doc_namespace, set()).add(e.source_uri)
    if not cited:
        return CitedDocs(set(), {}, set())
    try:
        return await cited_documents(org, cited, {namespace}, with_facts=True, for_emails=False)
    except Exception as e:  # noqa: BLE001 — source titles degrade, never fail the history
        degradations.partial("decision_history", "source_reach_unread", e)
        return CitedDocs(set(), {}, set(cited))


def _version_out(v: VersionRead, statement: str, docs: CitedDocs) -> DecisionVersionOut:
    """A version as `memory.history` serves it, with its sources by said time; a source
    folded past the lineage limit is left out, as the decision's `lineage_folded` counts
    it. A version that holds no memory version names no writer: its record stores none."""
    edges = sorted(
        (e for e in v.edges if e.stance != "folded"),
        key=lambda e: (
            as_aware_utc(e.said_at) if e.said_at else _EPOCH,
            e.doc_namespace,
            e.source_uri,
        ),
    )
    return DecisionVersionOut(
        version_id=v.version_id,
        said_at=v.said_at,
        current=v.current,
        superseded=v.status == "superseded",
        statement=statement,
        changed_by=v.changed_by,
        lineage=[_lineage_out(e, v, docs) for e in edges],
        memory_versions=[str(m) for m in v.memory_versions],
        source_gone=v.source_gone,
    )


def _lineage_out(e: EdgeRead, v: VersionRead, docs: CitedDocs) -> LineageOut:
    """One source of `v`. Its title, address and link are served only when the caller
    reads its namespace; the speaker of a version a person erasure scrubbed is left out."""
    readable = e.doc_namespace in docs.readable
    facts = docs.facts.get((e.doc_namespace, e.source_uri)) if readable else None
    quote = _quote_of(e, v.version_id)
    link, _kind = quote_link(
        e.origin,
        permalink=quote.permalink if quote is not None and readable else "",
        recording_link=facts.recording_link if facts is not None else "",
        source_link=facts.source_link if facts is not None else "",
    )
    speaker = "" if v.scrubbed else (quote.speaker if quote is not None else "") or e.speaker
    return LineageOut(
        origin=e.origin,
        source_title=facts.title if facts is not None else "",
        speaker=speaker,
        said_at=e.said_at,
        link=link,
        offset_ms=quote.offset_start_ms if quote is not None else None,
        address=_address(e.source_uri) if readable else "",
        stance=e.stance,
    )


def _quote_of(e: EdgeRead, version_id: str) -> Quote | None:
    """The quote of `e` that says the version: the first tagged with it, else the first
    that names no version; None when the edge holds neither."""
    return next((q for q in e.quotes if q.record_id == version_id), None) or next(
        (q for q in e.quotes if not q.record_id), None
    )


def _address(source_uri: str) -> str:
    """A source's address as a link names it: a mirrored copy's without its suffix."""
    try:
        return canonical(source_uri)
    except ValueError:
        return source_uri
