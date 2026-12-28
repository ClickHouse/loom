"""Reach in words (`Reach.lines`): one sentence per nonzero part of an org change's reach,
which the dashboard's confirm, the org plan, the CLI and the agent rendering print alike."""

from __future__ import annotations

from collections.abc import Sequence

from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.ontology_reach import REACH_SPELLINGS_MAX, Reach, Sample

# The namespaces a sentence names before "and {n} more".
NAMED: int = 3


def _count(n: int) -> str:
    return f"{n} namespace" if n == 1 else f"{n} namespaces"


def _names(names: Sequence[str], total: int) -> str:
    shown = list(names[:NAMED])
    more = max(total, len(names)) - len(shown)
    if more > 0:
        return f"{', '.join(shown)} and {more} more"
    if len(shown) > 1:
        return f"{', '.join(shown[:-1])} and {shown[-1]}"
    return shown[0] if shown else ""


def _in(sample: Sample) -> str:
    return _names(sample.names, sample.total)


def lines(reach: Reach, *, use: bool = False) -> list[str]:
    """The reach's sentences, in order; `use` words the memory-facts sentence of an org
    Use or Stop using of a seed relation."""
    out: list[str] = []
    copied, hidden = reach.copied, reach.hidden
    if copied.total or hidden.total:
        if copied.total:
            out.append(f"Copied in {_in(copied)}.")
        if hidden.total:
            out.append(f"Hidden in {_in(hidden)}.")
    else:
        out.append("No namespace copies or hides it.")
    shadows = reach.shadowed
    for shadow in shadows[:NAMED]:
        what = "Name" if shadow.name else "Alias"
        out.append(f"{what} {shadow.spelling} shadowed in {shadow.namespace}.")
    if len(shadows) > NAMED:
        out.append(f"And {len(shadows) - NAMED} more spellings shadowed.")
    for lost in reach.loses_parent[:NAMED]:
        loses = "loses its" if len(lost.types) == 1 else "lose their"
        out.append(
            f"In {lost.namespace}, {_names(lost.types, len(lost.types))} {loses} parent type "
            f"{lost.parent_type}."
        )
    if use:
        own = reach.memory_facts_own
        line = f"Memory facts follow this in {_count(reach.memory_facts_in)}"
        if own.total:
            keep = "keeps its" if own.total == 1 else "keep their"
            line += f"; {_in(own)} {keep} own setting"
        out.append(f"{line}.")
    elif reach.delivered_in:
        out.append(f"Delivered to agents in {_count(reach.delivered_in)} (has usage notes).")
    if reach.offered_in:
        out.append(f"Extraction offers it in {_count(reach.offered_in)}.")
    if reach.first_type_in:
        out.append(
            f"In {_count(reach.first_type_in)} it is the first entity type, so extraction "
            "starts typing entities and steering verbs there."
        )
    if reach.over_offer_in:
        verb = "passes" if reach.over_offer_in == 1 else "pass"
        out.append(
            f"{_count(reach.over_offer_in)} {verb} {OFFERED_ONTOLOGY_NAMES} accepted types, more "
            "than extraction offers per input."
        )
    if not reach.shadow_checked:
        out.append(
            "Shadowing not checked: the namespaces hold more than "
            f"{REACH_SPELLINGS_MAX:,} distinct spellings."
        )
    return out
