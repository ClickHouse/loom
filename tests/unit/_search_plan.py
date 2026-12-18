"""Plans and stand-ins for tests of `search.query`'s sections.

`search_plan` builds the plan `search_sections` reads from the fields a test names,
resolving the fan-out through `namespaces_to_search` as `build_plan` does, so a test
that patches the fan-out reads it. It prepares no tracker search and narrows no
consent: a test names its tracker plan and patches what it checks.
"""

from __future__ import annotations

import math
from typing import Any, Literal

from server.core.read_envelope import Coverage
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search.plan import SECTION_NAMES
from server.memory.app.loom_search.sections import SearchPlan
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan


class NoDeadline:
    """A deadline that never comes: every section is waited for."""

    def left(self) -> float:
        return math.inf


NO_DEADLINE = NoDeadline()

# The coverage of an answer a test builds by hand: every section it lists was searched.
SEARCHED = Coverage(complete=True, summary="")


async def search_plan(
    *,
    org: str,
    namespace: str,
    query: str,
    agent: str = "a",
    namespace_scope: Literal["this", "all_mine"] = "all_mine",
    repo_namespace: str = "",
    tracker_plan: TrackerSearchPlan | BaseException | None = None,
    narrowed: bool | None = None,
    **fields: Any,
) -> SearchPlan:
    """The plan of a `SearchInput` of these fields, over the namespaces the fan-out
    gives. The tracker section is listed only with a `tracker_plan`, and live only when
    `live` is set. `narrowed` defaults to the bound request scope's."""
    from server.auth.fanout import namespaces_to_search
    from server.identity.app.request_scope import request_scope

    if narrowed is None:
        narrowed = request_scope().narrowed

    input = SearchInput(
        org=org,
        namespace=namespace,
        agent=agent,
        query=query,
        namespace_scope=namespace_scope,
        **fields,
    )
    read, skipped = await namespaces_to_search(org, namespace, namespace_scope)
    sections = set(input.sections or SECTION_NAMES)
    if tracker_plan is None and not input.reviewed_only and not narrowed:
        sections.discard("tracker")
    if input.live:
        sections.add("live")
    return SearchPlan(
        input=input,
        org=org,
        namespace=namespace,
        agent=agent,
        query=query,
        top_k=input.top_k,
        namespace_scope=namespace_scope,
        namespaces=tuple(read),
        namespaces_skipped=tuple(skipped),
        repo_namespace=repo_namespace,
        tracker=tracker_plan,
        sections=frozenset(sections),
        narrowed=narrowed,
        view=input.coverage,
    )


def answered(payload: dict[str, Any]) -> tuple[dict[str, Any], Coverage]:
    """What a stand-in for `search_sections` returns: `payload` and a coverage block
    with no legs."""
    return payload, SEARCHED.model_copy()


def held_back_text(payload: dict[str, Any]) -> str:
    """The text summary's clause for the hits `answer_first` held back in `payload`, read
    from coverage legs as `search_sections` builds them from its counts."""
    from server.memory.app.loom_search.answer_first import (
        HELD_BACK,
        held_back_note,
        held_back_of,
    )

    held: dict[str, dict[str, int]] = payload.get(HELD_BACK, {})
    legs = [{"leg": name, "held_back": held_back_of(counts)} for name, counts in held.items()]
    below = sum(counts.get("below_precision_floor", 0) for counts in held.values())
    coverage = {
        "legs": [{**leg, "held_back": leg["held_back"].model_dump()} for leg in legs],
        "trimmed": {"below_floor": below},
    }
    return held_back_note(coverage, payload["memory"])
