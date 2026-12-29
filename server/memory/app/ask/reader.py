"""What every synthesis call of one ask reads besides the window: the answer
length and the premise check."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final

from server.llm import endpoint_posture
from server.memory.app.ask.identity import memory_identity_where
from server.memory.app.ask.pool import _AskRun
from server.memory.app.ask.question_shapes import is_count_intent
from server.memory.app.ask.result import _keys_of
from server.memory.app.ask.synthesis import _unkeyed_hit
from server.memory.domain.search_types import RowKey, hit_row_key, names_row, stored_namespace
from server.observability import degradations

logger = logging.getLogger(__name__)

# The `source` of a window hit that carries the identity of the stored row it quotes
# under a key made for the hit: a passage (`chunk:<session>:<n>`) and a current-state
# observation (`observation:<memory_key>`).
_QUOTING_SOURCES: Final = frozenset({"chunk", "observation"})


@dataclass(slots=True)
class _AskReader:
    """What every synthesis call of one ask reads besides the window: the
    notes, blocks and switches its prompt is built from, fixed once the
    window has settled. `first_kwargs` is the full set the first synthesis,
    its re-runs and the deep-first order's mid-tier escalation take; the
    escalation of a failed first answer and the deep pass take `later_kwargs`."""

    question: str
    answer_chars: int
    hedge_ident: str
    stage: str
    recent_block: str
    presupposition: bool
    record_note: bool
    inference_note: bool
    temporal_derive: bool
    chain_note: bool
    knowledge_block: str
    intent: Any
    omitted: list[Any]
    timeline: str
    premise_system: str
    world_knowledge: bool
    scratchpad: str
    # The ordering question's window turns; set by _prepare_synthesis.
    order_turns_text: str = ""
    order_turns_note: str = ""

    def first_kwargs(self) -> dict[str, Any]:
        return dict(
            raw_evidence=self.order_turns_text,
            hedge_ident=self.hedge_ident,
            stage=self.stage,
            recent_block=self.recent_block,
            presupposition=self.presupposition,
            record_note=self.record_note,
            inference_note=self.inference_note,
            temporal_derive=self.temporal_derive,
            chain_note=self.chain_note,
            knowledge_block=self.knowledge_block,
            intent=self.intent,
            omitted=self.omitted,
            timeline=self.timeline,
            premise_system=f"{self.premise_system}{self.order_turns_note}",
            world_knowledge=self.world_knowledge,
            scratchpad=self.scratchpad,
        )

    def later_kwargs(self, *, stage: str, raw_evidence: str = "") -> dict[str, Any]:
        """`first_kwargs` for a later call, with its own stage and source turns. It leaves
        out the ordering question's turns and their note: no benchmark has measured them
        in a later call. The stage is passed by keyword, the form the stage registry's
        test reads (`tests/unit/test_llm_stage_registry.py`)."""
        return self.first_kwargs() | {
            "stage": stage,
            "raw_evidence": raw_evidence,
            "premise_system": self.premise_system,
        }


def _answer_chars(
    question: str,
    intent: Any,
    *,
    max_answer_chars: int,
    default_answer_chars: int | None,
    settings: Any,
) -> int:
    """The answer-length cap the synthesizer writes to."""
    _settings = settings
    # Default answer length. The caller's max_answer_chars wins;
    # when it is 0 (unbounded) the deployment default
    # applies, except to breadth questions ("which / all / list", whose answer
    # is the set) and structured count/preference/affect answers (their ITEMS
    # lines are the working, the cap governs only the ANSWER line and the fold
    # already protects it). Latency is the target: the synthesis call is 88%
    # of memory.ask's 11 s median and the median winning answer is about
    # 1,000 characters.
    answer_chars = int(max_answer_chars or 0)
    if answer_chars <= 0:
        # The request may pin the deployment default for this call (0 = off).
        _default_chars = (
            int(default_answer_chars)
            if default_answer_chars is not None
            else int(_settings.memory_ask_default_answer_chars)
        )
        if _default_chars > 0:
            from server.memory.domain.synth_policy import is_breadth_query as _is_breadth

            if not _is_breadth(question) and not is_count_intent(intent):
                answer_chars = _default_chars
    return answer_chars


async def _check_premise(run: _AskRun, *, llm: Any, llm_cheap: Any) -> tuple[Any, str]:
    """The premise check against the pinned or human-verified
    rows in the window. Returns (the premise verdict, its system note). A row the window
    shows as its source passage (`bodies: "source"`) is left out: the pin or the
    attestation is on the fact's own text, which such a hit does not hold, and none binds
    the passage. A raw session turn that joined the window as a hit is left out too: its
    key is made for the hit and is not the key of a row the turn is stored in, so a pin on
    a memory row a writer stored under the same key is no pin on the turn
    (`synthesis._unkeyed_hit`). A passage and a current-state observation are left out
    for the same reason: each is keyed for the hit and carries the identity of the row it
    quotes (`_QUOTING_SOURCES`), and so is a memory the ask added by identifier under a
    key that starts with `chunk:`, which `ask.identifiers` builds as a passage. A governed
    definition is left out: its text is the shared copy's, and the trust read reads
    `loom.memory`, where a pin is no pin on that copy. So the check's prompts hold memory
    rows alone, each the text of the hit whose own stored row is the trusted one
    (`_trusted_in_pool`)."""
    search_input, _settings = run.search_input, run.settings
    premise = _ac_premise_default()
    if bool(_settings.memory_ask_premise_check):
        own_text = [
            m
            for m in run.memories
            if not _unkeyed_hit(m)
            and str(getattr(m, "source", "") or "") not in _QUOTING_SOURCES
            and not getattr(m, "governed", None)
        ]
        trusted = await _trusted_in_pool(search_input, own_text)
        if trusted:
            from server.memory.app import answer_consistency as _acp

            with endpoint_posture.carrying(run.read_from()):
                premise = await _acp.premise_check(
                    llm_cheap if llm_cheap is not None else llm, run.query_text, trusted
                )
    premise_system = ""
    if premise.conflict:
        from server.memory.app.answer_consistency import premise_note as _pn

        premise_system = _pn(premise)
    return premise, premise_system


def _ac_premise_default() -> Any:
    from server.memory.app.answer_consistency import PremiseVerdict

    return PremiseVerdict()


async def _trusted_in_pool(search_input: Any, memories: list[Any]) -> list[tuple[Any, Any]]:
    """The window's hits whose stored row is pinned or human-verified, each with its
    row's trust (`TrustedRow`), in window order, a row once. One FINAL read of the
    window's keys, matched to the hits by row (`hit_row_key`): a key holds a row for
    each writer and session, so a hit whose leg read no identity, or whose own row the
    read did not return, is not trusted. Nor is a hit whose leg did not read the namespace
    its row is in (`stored_namespace`): the wire names a labelled row under its target,
    and the row is stored in the target's derived shadow, so the wire's namespace does not
    say which of the two rows the hit is. Fails open to none."""
    from server.memory.app.answer_consistency import trusted_rows
    from server.memory.store.sql import attested_sql

    keys = _keys_of(memories)
    identity = await memory_identity_where(search_input) if keys else None
    if not keys or identity is None:
        return []
    where, params = identity
    try:
        from server.core.ch import get_client

        ch = get_client()
        # Verified = an attestation that binds the row's current content; an
        # actor over edited (or unhashed) content is not trusted.
        rows = await ch.query_all(
            f"""
            SELECT namespace, agent, user_id, session_id, memory_key, pinned, verified_by,
                   {attested_sql()} AS attested
            FROM loom.memory FINAL
            WHERE {" AND ".join(where)}
              AND memory_key IN {{keys:Array(String)}}
              AND status = 'active'
              AND (pinned = 1 OR {attested_sql()})
            """,
            params={**params, "keys": keys},
        )
        trusted = trusted_rows([dict(r) for r in rows])
        found: dict[RowKey, tuple[Any, Any]] = {}
        for m in memories:
            row = hit_row_key(m)
            if names_row(m) and stored_namespace(m) and row in trusted:
                found.setdefault(row, (m, trusted[row]))
    except Exception as e:  # noqa: BLE001 — a trust read or its match never blocks an answer
        degradations.partial("memory.ask", "trust_unread", e)
        logger.warning("memory.ask trusted-row read failed (open): %s", e)
        return []
    return list(found.values())
