"""The evidence check of `decision.record`: whether the stored turns a call names state the
people fields it sends, so the server stores each as `stated` rather than `asserted`
(docs/features/tasks-and-decisions.md, "Who decided, who owns it").

Each reference names a meeting or chat document in a namespace the caller reads and a turn
or a time in its recording. The turns around it are read as the review queue reads them
(`discussion_reads`): the live revision's turn map and its text. One model call per record
asks, for each field, for the words that state it; a field is stated only when its words
are found in a reference's turns (`decision_extract.quote_range`) and name its value. A
reference in a namespace the caller cannot read, in a per-item mirror or a derived shadow,
or to a document that is gone, withheld or holds no turn map, supports nothing and is
never named back. A read that fails, or a call that fails, runs past
`EVIDENCE_CHECK_TIMEOUT_S` or answers no readable reply, supports nothing either, and
notes `decision_evidence: unread` in the answer's `degraded`.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from server.core import naming
from server.knowledge.app import discussion_reads
from server.knowledge.app.readable import readable_subset
from server.memory.api.models_decision import EvidenceRef
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_people import names_person, states_date
from server.observability import degradations
from server.observability.genai import llm_stage
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

# not a setting: the bound of the support call, beside the extractor's call deadline
EVIDENCE_CHECK_TIMEOUT_S: Final = 10.0
_STAGE: Final = "decision_support"


@dataclass(frozen=True, slots=True)
class EvidenceVerdicts:
    """The people fields the evidence states, and whether a read or the call failed."""

    supported: frozenset[str] = frozenset()
    unread: bool = False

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
        windows = await _windows(org, namespace, refs)
    except Exception as e:  # noqa: BLE001 — an unread reference leaves the fields asserted
        return _unread(e)
    if not windows:
        return EvidenceVerdicts()
    asked = {name: v.isoformat() if isinstance(v, date) else v for name, v in fields.items()}
    try:
        quotes = await _quotes(asked, windows)
    except Exception as e:  # noqa: BLE001 — a failed check leaves the fields asserted
        return _unread(e)
    if quotes is None:
        return _unread("the reply is not the JSON asked for")
    stated = {
        name
        for name, quote in quotes.items()
        if any(_states(quote, fields[name], text) for text in windows)
    }
    return EvidenceVerdicts(frozenset(stated))


def _unread(reason: BaseException | str) -> EvidenceVerdicts:
    why = reason if isinstance(reason, str) else type(reason).__name__
    log.warning("decision.record: evidence not checked: %s", why)
    # The note names no reason: the answer says only that the evidence went unread.
    degradations.partial("decision_evidence", "unread")
    return EvidenceVerdicts(unread=True)


def _states(quote: str, value: str | date, text: str) -> bool:
    """Whether `quote` is in `text` and names `value`: a date for `due`, a person else."""
    span = dx.quote_range(quote, text)
    if span is None:
        return False
    found = text[span[0] : span[1]]
    return states_date(found, value) if isinstance(value, date) else names_person(found, value)


async def _windows(org: str, namespace: str, refs: Sequence[EvidenceRef]) -> list[str]:
    """The text of each reference's turns the caller may read, cut to
    EVIDENCE_WINDOW_CHARS; a reference that reads none is left out."""
    by_ns: defaultdict[str, list[EvidenceRef]] = defaultdict(list)
    for ref in refs:
        by_ns[ref.namespace or namespace].append(ref)
    others = sorted(n for n in by_ns if n != namespace)
    readable = [
        n
        for n in await readable_subset(org, namespace, others)
        if n in by_ns and not (naming.is_mirror_name(n) or naming.is_shadow(n))
    ]
    found = await asyncio.gather(*(_namespace_windows(org, n, by_ns[n]) for n in readable))
    return [text for texts in found for text in texts]


async def _namespace_windows(org: str, namespace: str, refs: list[EvidenceRef]) -> list[str]:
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
    out: list[str] = []
    for ref in refs:
        f = facts.get(ref.source_uri)
        key = (ref.source_uri, f.revision) if f is not None else None
        turn_map, text = (maps.get(key), texts.get(key)) if key is not None else (None, None)
        if turn_map is None or text is None:
            continue
        turns = dx.evidence_turns(turn_map.turns, turn=ref.turn, offset_ms=ref.offset_ms)
        window = "\n".join(text[t.char_start : t.char_end] for t in turns)
        if window.strip():
            out.append(window[: dx.EVIDENCE_WINDOW_CHARS])
    return out


async def _quotes(asked: Mapping[str, str], windows: Sequence[str]) -> dict[str, str] | None:
    """field -> the words the model quotes for it, from one call bounded by
    EVIDENCE_CHECK_TIMEOUT_S; None for a reply that is not the asked-for JSON."""
    from server.llm.client import get_llm_client
    from server.llm.json_text import strip_code_fence

    user = dx.field_support_prompt(asked, windows)
    with llm_stage(_STAGE):
        async with asyncio.timeout(EVIDENCE_CHECK_TIMEOUT_S):
            res = await get_llm_client().complete(
                dx.EVIDENCE_SYSTEM,
                user,
                max_tokens=llm_max_tokens(_STAGE),
                response_format={"type": "json_object"},
            )
    return dx.parse_field_support(strip_code_fence(res.text), asked)
