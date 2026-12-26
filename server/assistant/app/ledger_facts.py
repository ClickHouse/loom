"""An answer's facts on its ledger row: counts, states and codes, never text.

The facts ride the answer's request work bag (`RequestWork.answer_facts`), which the
ledger flattens onto the row as `out_<key>` (`event_args.request_work_columns`): the op
transport's row and the chat route's row each write with that bag current, so both carry
them, whatever the request body held. A mirrored answer's row is marked and keeps none of
them (`event_args.marked_request_args`).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, TypedDict, Unpack

from server.assistant.api.models import AssistantChart, AssistantCompletion, ChartDropped
from server.assistant.app.tools import LIVE_OP
from server.assistant.domain import composite_parts
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.receipts import bare
from server.auth.reach import AudienceKind
from server.core.read_envelope import Coverage
from server.core.request_work import RequestWork
from server.observability.event_args import RESULT_PREFIX, coverage_columns

if TYPE_CHECKING:
    from server.assistant.app.agent import State

log = logging.getLogger(__name__)


class AnswerFacts(TypedDict, total=False):
    """What an answer reports that its facts count: what it read, what its searches
    covered, and how it ran once it ended."""

    searched: Sequence[str]
    coverage: Coverage | None
    completion: AssistantCompletion | None
    # Its turn key's claim: whether it was checked (None for no key), and its state.
    turn_key_checked: bool | None
    turn_key_state: str
    # Its set, and the kind of audience it read for (`self` for the asker alone).
    answer_set: AnswerSet
    audience: AudienceKind
    # The charts it sent, and those it left out.
    charts: Sequence[AssistantChart]
    charts_dropped: Sequence[ChartDropped]


def facts(state: State | None, **answer: Unpack[AnswerFacts]) -> dict[str, str]:
    """The ledger facts of an answer whose agent state is `state` (None for a request
    that ran none) and which reported `answer`.

    - With the state: `cache_read_tokens` and `cache_write_tokens`, the prompt tokens
      its model turns read from and wrote to the provider's cache; `corpus_mode`, `true`
      when it ran in corpus mode; `planned_ops`, the ops of its host plan, comma-joined;
      `wrapped_up`, `true` when it was asked to finish from what it held;
      `wrap_up_trigger`, the budget that asked ('' for none); `recoverable_codes`, each
      code its calls were refused with as the model could correct and how often
      (`CODE:n`, comma-joined in code order); `repeats`, how many of its calls repeated
      an earlier one; `effort`, the reasoning effort its turns were sent with ('' for
      none); `reasoning_tokens`, their reasoning tokens ('' unless every turn reported a
      count: unknown, never 0); once it read its catalogue, `catalogue_read`, `ok` or
      `failed`, which tells a failed read from a namespace without a corpus; once it
      fitted the caller's history, `history_used` as `read/left_out/cut`, counts alone;
      and, once it ran a composite read, `composite_part_states`, each status its parts
      answered and how often (`status=n`, comma-joined in status order), never a part's
      id or result.
    - With `searched`: `searched_count`, how many distinct sets of search filters it used.
    - With a coverage block: `coverage_complete` and `coverage_legs` as a search's own
      row has them (`event_args.coverage_columns`): leg states and reasons, never a
      source's name.
    - With a completion: its `cost_status` and `outcome`.
    - With a turn key: `turn_key_checked` (`true` or `false`) and `turn_key_state`
      (`claimed`, or `unchecked` when the claim store could not answer), never the key.
    - With its set: `namespaces_read`, how many namespaces it read, home included, and
      `namespaces_skipped`, how many it was asked to read and left out, never a name.
    - With an audience kind: `audience`, the kind alone (`self`, `user`, `group`,
      `everyone`, `public`), never who; the ledger's own audience column names it.
    - With charts: `charts`, each as `<12 hex of its receipt digest>:<mark>:<points>`,
      comma-joined, never a title, a column or a value.
    - With charts left out: `charts_dropped`, each reason and how often (`reason:n`,
      comma-joined in the order the reasons came).
    """
    out: dict[str, str] = {}
    if state is not None:
        out["cache_read_tokens"] = str(state.cache_read_tokens)
        out["cache_write_tokens"] = str(state.cache_write_tokens)
        out["corpus_mode"] = "true" if state.corpus else "false"
        out["planned_ops"] = ",".join(state.planned)
        out["wrapped_up"] = "true" if state.wrapped else "false"
        out["wrap_up_trigger"] = state.wrap_up_trigger
        codes = Counter(c.code for c in state.calls if c.outcome == "recoverable")
        out["recoverable_codes"] = ",".join(f"{code}:{n}" for code, n in sorted(codes.items()))
        out["repeats"] = str(sum(c.outcome == "repeat" for c in state.calls))
        out["effort"] = state.effort
        out["reasoning_tokens"] = "" if state.reasoning is None else str(state.reasoning)
        if state.catalogue is not None:
            out["catalogue_read"] = "failed" if state.catalogue.failed else "ok"
        if (used := state.history_used) is not None:
            out["history_used"] = f"{used.read}/{used.left_out}/{used.cut}"
        if states := _part_states(state):
            out["composite_part_states"] = states
    if (searched := answer.get("searched")) is not None:
        out["searched_count"] = str(len(searched))
    if (coverage := answer.get("coverage")) is not None:
        columns = coverage_columns({"coverage": coverage.model_dump(mode="json")})
        out |= {key.removeprefix(RESULT_PREFIX): value for key, value in columns.items()}
    if (completion := answer.get("completion")) is not None:
        out["cost_status"] = completion.cost_status
        out["outcome"] = completion.outcome
    if (checked := answer.get("turn_key_checked")) is not None:
        out["turn_key_checked"] = "true" if checked else "false"
        out["turn_key_state"] = answer.get("turn_key_state", "")
    if (answer_set := answer.get("answer_set")) is not None:
        out["namespaces_read"] = str(len(answer_set.namespaces))
        out["namespaces_skipped"] = str(answer_set.unread_count)
    if audience := answer.get("audience"):
        out["audience"] = audience
    if charts := answer.get("charts"):
        out["charts"] = ",".join(f"{bare(c.receipt)[:12]}:{c.mark}:{c.points}" for c in charts)
    if dropped := answer.get("charts_dropped"):
        reasons = Counter(d.reason for d in dropped)
        out["charts_dropped"] = ",".join(f"{reason}:{n}" for reason, n in reasons.items())
    return out


def _part_states(state: State) -> str:
    """Each status the parts of the answer's composite calls answered, and how often, as
    `status=n` comma-joined in status order; '' when it ran none."""
    states = Counter(
        str(part.get("status"))
        for receipt in state.receipts
        if receipt.op == LIVE_OP
        for call in composite_parts.composite_calls(receipt.result)
        for part in call["parts"]
        if isinstance(part, dict)
    )
    return ",".join(f"{status}={n}" for status, n in sorted(states.items()))


def record(work: RequestWork | None, state: State | None, **answer: Unpack[AnswerFacts]) -> None:
    """Add the answer's `facts` to `work`, its request work bag; nothing without one."""
    if work is None:
        return
    try:
        work.answer_facts.update(facts(state, **answer))
    except Exception as e:  # noqa: BLE001 — a ledger fact must not fail an answer
        log.debug("assistant ledger facts not recorded: %s", type(e).__name__)


__all__ = ["AnswerFacts", "facts", "record"]
