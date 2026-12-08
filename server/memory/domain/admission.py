"""The one admission of a memory write, called by the commit function of each storage
authority, so both run the same checks in the same order."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.core.errors import BackendUnavailableError, ChecksRequiredError
from server.memory.domain import suite_gate
from server.memory.domain.proposal_review import enforce_review
from server.memory.domain.suite_gate import SuiteAnswer


def admit(
    rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any], *, suite: SuiteAnswer
) -> None:
    """Admit `rows` over `current`, the heads read for their identity keys, or raise the
    first refusal. The order is fixed:

    1. the pending-content permit: pending content is activated, or its review state
       dropped, only under a reviewer's exact permit (`enforce_review`);
    2. a namespace's review rule, which holds this place in the order and reads
       nothing here;
    3. the required regression suite: new served content under a key a required suite
       covers needs satisfied checks for that content (`suite`, the answer of the read
       the commit function made before its commit section).

    A check is a keyword-only argument its commit functions must pass, never an optional
    one: a commit function that leaves it out fails when it is called in a unit test,
    not on a write in production.

    A candidate the answer does not name refuses with 503: a read that failed, and a
    commit path that made none, write a pin and refuse new content."""
    enforce_review(rows, current)
    held, unanswered = suite_gate.held(suite_gate.newest(rows), current, suite)
    if held:
        raise ChecksRequiredError(held, narrowed=suite.narrowed)
    if unanswered:
        raise BackendUnavailableError(
            "the regression suites of the namespace could not be read; nothing was written"
        )
