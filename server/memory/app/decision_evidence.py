"""The evidence check of `decision.record`: whether the stored turns a call names state the
people fields it sends, so the server stores each as `stated` rather than `asserted`
(docs/features/tasks-and-decisions.md, "Who decided, who owns it").

Each reference names a meeting or chat document in a namespace the caller reads (`@me`, the
caller's personal collection) and a turn or a time in its recording. The turns around it
are read as the review queue reads them (`discussion_reads`): the live revision's turn map
and its text. The namespaces whose turns are sent to the model are noted as the request's
reads, so the run's record holds them (`server.memory.app.run_reads`). One model call per
record asks, for each field, for the words that state it; a field is stated only when its
words are found in a reference's turns (`decision_extract.quote_range`), hold at least
MIN_SPAN_CHARS and a word beyond the value and the speakers' labels, and name its value. A
reference in a namespace the caller cannot read, in a mirror, a code store or a derived
shadow, or to a document that is gone, withheld or holds no turn map, supports nothing and
is never named back. A read that fails, or a call that fails, is refused by the org's
model-call switch, runs past `EVIDENCE_CHECK_TIMEOUT_S` or answers no readable reply,
supports nothing either, and notes `decision_evidence: unread` in the answer's `degraded`.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core import naming, request_work
from server.knowledge.app import discussion_reads
from server.knowledge.app.readable import readable_subset
from server.llm.customer import ModelCallsDisabled
from server.memory.api.models_decision import EvidenceRef
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_people import names_person, says_more, states_date
from server.memory.domain.decision_statement import collapse_ws
from server.observability import degradations
from server.observability.genai import llm_stage
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

# not a setting: the bound of the support call, beside the extractor's call deadline
EVIDENCE_CHECK_TIMEOUT_S: Final = 10.0


@dataclass(frozen=True, slots=True)
class EvidenceVerdicts:
    """The people fields the evidence states, and whether a read or the call failed."""

    supported: frozenset[str] = frozenset()
    unread: bool = False
    # The org's model calls are switched off: sending the evidence again cannot help.
    calls_off: bool = False

    def supports(self, field: str) -> bool:
        return field in self.supported


async def check(
    org: str, namespace: str, refs: Sequence[EvidenceRef], fields: Mapping[str, str | date]
) -> EvidenceVerdicts:
    """The fields of `fields` (name -> the value sent) that the turns `refs` name state.
    Never raises: a failed read or call supports nothing and is noted in `degraded`."""
    if not refs or not fields:
        return EvidenceVerdicts()
    try:
        found = await _windows(org, namespace, refs)
    except Exception as e:  # noqa: BLE001 — an unread reference leaves the fields asserted
        return _unread(e)
    windows = [w for ws in found.values() for w in ws]
    if not windows:
        return EvidenceVerdicts()
    # The turns the model is sent are a read of their namespaces, recorded among the run's
    # reads beside the call's own namespace, which the record holds when nothing is noted.
    for name in sorted({namespace, *found}):
        request_work.note_served(name)
    asked = {name: v.isoformat() if isinstance(v, date) else v for name, v in fields.items()}
    try:
        quotes = await _quotes(asked, [w.text for w in windows])
    except ModelCallsDisabled:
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


def _unread(reason: BaseException | str, *, calls_off: bool = False) -> EvidenceVerdicts:
    why = reason if isinstance(reason, str) else type(reason).__name__
    log.warning("decision.record: evidence not checked: %s", why)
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
) -> dict[str, list[dx.EvidenceWindow]]:
    """namespace -> the windows of its references whose turns the caller may read; a
    namespace or a reference that reads none is left out, as is `@me` from a caller with
    no personal collection."""
    auth = current_auth()
    by_ns: defaultdict[str, list[EvidenceRef]] = defaultdict(list)
    for ref in refs:
        try:
            by_ns[personal_namespace(auth, org, ref.namespace or namespace)].append(ref)
        except ValueError:
            continue
    others = sorted(n for n in by_ns if n != namespace)
    readable = [
        n
        for n in await readable_subset(org, namespace, others)
        if n in by_ns and not naming.is_reserved_name(n)
    ]
    found = await asyncio.gather(*(_namespace_windows(org, n, by_ns[n]) for n in readable))
    return {n: ws for n, ws in zip(readable, found, strict=True) if ws}


async def _namespace_windows(
    org: str, namespace: str, refs: list[EvidenceRef]
) -> list[dx.EvidenceWindow]:
    """The windows of `refs`, all in `namespace`: the live heads first, then their turn
    maps and texts at those revisions, side by side."""
    facts = await discussion_reads.item_facts(org, namespace, sorted({r.source_uri for r in refs}))
    pairs = sorted({(uri, f.revision) for uri, f in facts.items()})
    if not pairs:
        return []
    maps, texts = await asyncio.gather(
        discussion_reads.turn_maps(org, namespace, pairs),
        discussion_reads.turn_texts(org, namespace, pairs),
    )
    out: list[dx.EvidenceWindow] = []
    for ref in refs:
        f = facts.get(ref.source_uri)
        key = (ref.source_uri, f.revision) if f is not None else None
        turn_map, text = (maps.get(key), texts.get(key)) if key is not None else (None, None)
        if turn_map is None or text is None:
            continue
        window = dx.evidence_window(text, turn_map.turns, turn=ref.turn, offset_ms=ref.offset_ms)
        if window.text.strip():
            out.append(window)
    return out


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
