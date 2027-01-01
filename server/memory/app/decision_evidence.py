"""The evidence check of `decision.record`: whether the stored turns a call names state the
people fields it sends, so the server stores each as `stated` rather than `asserted`
(docs/features/tasks-and-decisions.md, "Who decided, who owns it").

Each reference names a meeting or chat document in a namespace the caller reads (`@me`, the
caller's personal collection) and a turn or a time in its recording. The document is the
one `knowledge.get` serves the caller at its address: the namespace's own head the
request's label scope admits, under the namespace or its derived shadow
(`source_claims.served_documents`), else a copy in the namespace's mirrors the caller's
access list admits now (`source_documents.admitted_copies`). Its turn map and text are read
at the revision found, as the review queue reads them (`discussion_reads`); a copy's as
`source_documents.get` reads its text, as private work with sequential consistency. Each
document whose turns were read is noted as the request's read as `knowledge.get` notes it
(`read_receipts.note_document`), beside the call's own namespace, so the run's record holds
them (`server.memory.app.run_reads`). One model call per record asks, for each field, for
the words that state it, as private work once the request planned a mirror read, as
`knowledge.synthesize` calls a model. A field is stated only when its words are found in a
reference's turns (`decision_extract.quote_range`), hold at least MIN_SPAN_CHARS and a word
beyond the value and the speakers' labels, and name its value. A reference in a namespace
the caller cannot read, one that names a mirror, a code store or a derived shadow itself, a
head the label scope does not admit, a copy the caller's list does not admit, and a
document that is gone, withheld or holds no turn map support nothing and are never named
back. A read that fails (a namespace's read check or a mirror's admission that could not
run included), or a call that fails, is refused by the org's model-call switch, runs past
`EVIDENCE_CHECK_TIMEOUT_S` or answers no readable reply, supports nothing either, and notes
`decision_evidence: unread` in the answer's `degraded`. So does a check while model calls
are off, for the deployment (`LOOM_LLM_PROVIDER=none`) or the org, or while the org's switch
cannot be read: it reads no reference.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from server.auth import fail_closed
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core import naming, request_work
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc_second
from server.core.diagnostics import private_work
from server.knowledge.app import (
    copy_freshness,
    discussion_reads,
    source_access,
    source_claims,
    source_documents,
)
from server.knowledge.app.readable import readable_subset
from server.knowledge.domain.discussion import TurnMap
from server.llm import customer
from server.memory.api.models_decision import EvidenceRef
from server.memory.app import read_receipts
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_people import names_person, says_more, states_date
from server.memory.domain.decision_statement import collapse_ws
from server.observability import degradations
from server.observability.genai import llm_stage
from server.settings import settings
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

# not a setting: the bound of the support call, beside the extractor's call deadline
EVIDENCE_CHECK_TIMEOUT_S: Final = 10.0


@dataclass(frozen=True, slots=True)
class EvidenceVerdicts:
    """The people fields the evidence states, and whether a read or the call failed."""

    supported: frozenset[str] = frozenset()
    unread: bool = False
    # Model calls are off, for the org or the whole deployment: sending the evidence again
    # cannot help.
    calls_off: bool = False

    def supports(self, field: str) -> bool:
        return field in self.supported


@dataclass(frozen=True, slots=True)
class _Head:
    """Where a reference's document is read: its namespace (the target's derived shadow for
    a labelled document, a mirror for a mirrored copy), its address there, the revision and
    row version read, and the row's label columns, None for a mirrored copy, whose read
    selects none."""

    namespace: str
    source_uri: str
    revision: int
    version: int
    label_set_id: int | None = None
    reach_removed: tuple[str, ...] | None = None


class _Unchecked(Exception):
    """Whether the caller may read a reference could not be checked: a namespace's read
    check, or a mirrored copy's admission, could not run. The evidence goes unread rather
    than read past the check, so a reference the caller can read is never left out
    unsaid."""


async def check(
    org: str, namespace: str, refs: Sequence[EvidenceRef], fields: Mapping[str, str | date]
) -> EvidenceVerdicts:
    """The fields of `fields` (name -> the value sent) that the turns `refs` name state.
    Never raises: a failed read or call supports nothing and is noted in `degraded`. With
    model calls off for the deployment (LOOM_LLM_PROVIDER=none) or switched off for the
    org, nothing is read; a switch that cannot be read fails the check."""
    if not refs or not fields:
        return EvidenceVerdicts()
    try:
        if settings.llm_disabled() or await customer.switched_off(org):
            return _unread("model calls are off", calls_off=True)
        found = await _windows(org, namespace, refs)
    except Exception as e:  # noqa: BLE001 — an unread reference leaves the fields asserted
        return _unread(e)
    if not found:
        return EvidenceVerdicts()
    _note_reads(namespace, [head for head, _w in found])
    windows = [w for _head, w in found]
    asked = {name: v.isoformat() if isinstance(v, date) else v for name, v in fields.items()}
    try:
        with private_work() if request_work.mirror_marked() else nullcontext():
            quotes = await _quotes(asked, [w.text for w in windows])
    except customer.ModelCallsDisabled:
        return _unread("the org's model calls are switched off", calls_off=True)
    except Exception as e:  # noqa: BLE001 — a failed check leaves the fields asserted
        return _unread(e)
    if quotes is None:
        return _unread("the reply is not the JSON asked for")
    stated = {
        name
        for name, quote in quotes.items()
        if any(_states(quote, fields[name], w) for w in windows)
    }
    return EvidenceVerdicts(frozenset(stated))


def _note_reads(namespace: str, heads: Sequence[_Head]) -> None:
    """Note the call's own namespace, which the record holds when nothing is noted, and
    each document whose turns were read as `knowledge.get` notes the document it serves:
    its revision and label columns, and a mirrored copy as a served item."""
    request_work.note_served(namespace)
    for h in dict.fromkeys(heads):
        read_receipts.note_document(
            h.namespace,
            h.source_uri,
            revision=h.revision,
            doc_version=h.version,
            label_set_id=h.label_set_id,
            reach_removed=h.reach_removed,
        )


def _unread(reason: BaseException | str, *, calls_off: bool = False) -> EvidenceVerdicts:
    why = reason if isinstance(reason, str) else type(reason).__name__
    # Model calls switched off are configured so, not a fault to warn of at every call.
    level = logging.DEBUG if calls_off else logging.WARNING
    log.log(level, "decision.record: evidence not checked: %s", why)
    # The note names no reason: the answer says only that the evidence went unread.
    degradations.partial("decision_evidence", "unread")
    return EvidenceVerdicts(unread=True, calls_off=calls_off)


def _states(quote: str, value: str | date, window: dx.EvidenceWindow) -> bool:
    """Whether `quote` is in the window and states `value`, a date for `due` and a person
    else: the words found hold at least MIN_SPAN_CHARS and a word beyond the value and the
    speakers' labels, so a quote of the bare name or date states nothing."""
    span = dx.quote_range(quote, window.text)
    if span is None:
        return False
    found = window.text[span[0] : span[1]]
    if len(collapse_ws(found)) < dx.MIN_SPAN_CHARS or not says_more(found, value, window.speakers):
        return False
    return states_date(found, value) if isinstance(value, date) else names_person(found, value)


async def _windows(
    org: str, namespace: str, refs: Sequence[EvidenceRef]
) -> list[tuple[_Head, dx.EvidenceWindow]]:
    """The window of each reference whose turns the caller may read, with where they were
    read; a namespace the caller cannot read, one with a reserved name and `@me` from a
    caller with no personal collection read none. Raises when a namespace's read check
    could not run."""
    auth = current_auth()
    by_ns: defaultdict[str, list[EvidenceRef]] = defaultdict(list)
    for ref in refs:
        try:
            by_ns[personal_namespace(auth, org, ref.namespace or namespace)].append(ref)
        except ValueError:
            continue
    others = sorted(n for n in by_ns if n != namespace)
    names, unverified = await fail_closed.noting_failures(readable_subset(org, namespace, others))
    if unverified:
        raise _Unchecked
    readable = [n for n in names if n in by_ns and not naming.is_reserved_name(n)]
    found = await asyncio.gather(*(_namespace_windows(org, n, by_ns[n]) for n in readable))
    return [pair for pairs in found for pair in pairs]


async def _namespace_windows(
    org: str, namespace: str, refs: list[EvidenceRef]
) -> list[tuple[_Head, dx.EvidenceWindow]]:
    """The windows of `refs`, all in `namespace`: the heads `knowledge.get` serves first,
    the namespace's own or else an admitted mirrored copy's, then their turn maps and
    texts at those revisions."""
    uris = sorted({r.source_uri for r in refs})
    own = await source_claims.served_documents(
        org, namespace, await copy_freshness.served(org, namespace, uris)
    )
    heads = {uri: _served_head(uri, row) for uri, row in own.items()}
    if missing := [uri for uri in uris if uri not in heads]:
        heads |= await _mirrored_heads(org, namespace, missing)
    turns = await _turns(org, list(heads.values()))
    out: list[tuple[_Head, dx.EvidenceWindow]] = []
    for ref in refs:
        head = heads.get(ref.source_uri)
        if head is None or (read := turns.get(head)) is None:
            continue
        turn_map, text = read
        window = dx.evidence_window(text, turn_map.turns, turn=ref.turn, offset_ms=ref.offset_ms)
        if window.text.strip():
            out.append((head, window))
    return out


def _served_head(uri: str, row: Mapping[str, Any]) -> _Head:
    """The head of `row`, a document `source_claims.served_documents` serves at `uri`."""
    return _Head(
        str(row["namespace"]),
        uri,
        int(row["revision"]),
        int(row["version"]),
        int(row.get("label_set_id") or 0),
        tuple(str(e) for e in row.get("reach_removed") or ()),
    )


async def _mirrored_heads(org: str, namespace: str, uris: Sequence[str]) -> dict[str, _Head]:
    """uri -> the mirrored copy of each of `uris` the caller's access list admits now,
    the newest ingested when several sources hold one, as `knowledge.get` reads it; {}
    for a namespace with no mirrored source. Raises when the admission could not be
    checked: every mirror read fails closed."""
    plan = await source_access.prepare(org, [namespace])
    if not plan.marked:
        return {}
    pairs = [
        (mirror, f"{uri}#{source}")
        for (mirror, source), original in sorted(plan.discovery_sources.items())
        if original == namespace
        for uri in uris
    ]
    admitted = await source_documents.admitted_copies(plan, namespace, pairs) if pairs else []
    if plan.failed or plan.unread:
        raise _Unchecked
    out: dict[str, _Head] = {}
    for item in sorted(admitted, key=lambda a: to_naive_utc_second(a.document["ingested_at"])):
        doc = item.document
        copy = str(doc["source_uri"])
        out[copy.rpartition("#")[0]] = _Head(
            str(doc["namespace"]), copy, int(doc["revision"]), int(doc["version"])
        )
    return out


async def _turns(org: str, heads: Sequence[_Head]) -> dict[_Head, tuple[TurnMap, str]]:
    """The turn map and text of each head that has both at its revision, read per
    namespace."""
    by_ns: defaultdict[str, list[_Head]] = defaultdict(list)
    for h in heads:
        by_ns[h.namespace].append(h)
    names = sorted(by_ns)
    pairs = {n: [(h.source_uri, h.revision) for h in by_ns[n]] for n in names}
    found = await asyncio.gather(*(_namespace_turns(org, n, pairs[n]) for n in names))
    out: dict[_Head, tuple[TurnMap, str]] = {}
    for n, (maps, texts) in zip(names, found, strict=True):
        for h, pair in zip(by_ns[n], pairs[n], strict=True):
            turn_map, text = maps.get(pair), texts.get(pair)
            if turn_map is not None and text is not None:
                out[h] = (turn_map, text)
    return out


async def _namespace_turns(
    org: str, namespace: str, pairs: list[tuple[str, int]]
) -> tuple[dict[tuple[str, int], TurnMap], dict[tuple[str, int], str]]:
    """The turn maps and texts of `pairs`, all in `namespace`, side by side. A mirror's
    copy is read as `source_documents.get` reads its text."""
    with _copy_reads() if naming.is_mirror_name(namespace) else nullcontext():
        return await asyncio.gather(
            discussion_reads.turn_maps(org, namespace, pairs),
            discussion_reads.turn_texts(org, namespace, pairs),
        )


@contextmanager
def _copy_reads() -> Iterator[None]:
    """A mirrored copy's reads: private work whose label condition, should it rest on a
    grant that could not be read, still marks the answer the server's
    (`fail_closed.private_answer`), and sequentially consistent, so a lagging replica
    cannot answer the copy at another revision than its admission read."""
    with fail_closed.private_answer(), sequential_reads():
        yield


async def _quotes(asked: Mapping[str, str], windows: Sequence[str]) -> dict[str, str] | None:
    """field -> the words the model quotes for it, from one call bounded by
    EVIDENCE_CHECK_TIMEOUT_S; None for a reply that is not the asked-for JSON."""
    from server.llm.client import get_llm_client
    from server.llm.json_text import strip_code_fence

    user = dx.field_support_prompt(asked, windows)
    with llm_stage("decision_evidence"):
        async with asyncio.timeout(EVIDENCE_CHECK_TIMEOUT_S):
            res = await get_llm_client().complete(
                dx.EVIDENCE_SYSTEM,
                user,
                max_tokens=llm_max_tokens("decision_evidence"),
                response_format={"type": "json_object"},
            )
    return dx.parse_field_support(strip_code_fence(res.text), asked)
