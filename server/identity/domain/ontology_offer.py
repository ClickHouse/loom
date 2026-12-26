"""What memory extraction offers a model call: the namespace's accepted entity types and the
verbs memory facts use, at most `OFFERED_ONTOLOGY_NAMES` of each per input
(docs/features/entity-graph.md#entity-types).

While every type and every verb fits, each input is offered all of them in name order, so
the extraction's system prompt is the same for every input of the namespace and the
provider keeps its prefix cached. Past the cap the offer is the input's own: the types
whose name or alias the input names, in the order it names them, then the parent types of
those, then the rest by name; the verbs the same way, without the parent step. A name is
found as delivery finds one (`vocabulary_match.Matcher` over `vocabulary_fold`), but
without the common-word guard: the guard keeps a common word from delivering a term's
notes, while here a match only moves a term up the list.

Pure. `ontology_layers.derive` builds each snapshot's `Offerable`; `offer` reads it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Final, NamedTuple

from server.identity.domain.vocabulary_fold import fold_tokens
from server.identity.domain.vocabulary_match import Matcher, MatchKey, match_text

if TYPE_CHECKING:
    from server.identity.domain.ontology_layers import OntologySnapshot

# The entity types, and the verbs, one input is offered.
# not a setting: the size of the prompt block, which list_ontology and validate name too
OFFERED_ONTOLOGY_NAMES: Final = 20
# The aliases an offered type shows, the first in stored order; every alias matches.
ALIASES_SHOWN: Final = 3


class OfferedType(NamedTuple):
    name: str
    description: str
    aliases: tuple[str, ...]  # the first ALIASES_SHOWN, in stored order
    parent: str  # its accepted parent type; '' for a top-level type


@dataclass(frozen=True)
class Offerable:
    """Every type and verb a namespace's extraction may offer, each kind by name, and the
    spellings an input names them by."""

    types: tuple[OfferedType, ...]
    verbs: tuple[str, ...]
    # every alias of each type, then of each verb, aligned with `types` + `verbs`
    all_aliases: tuple[tuple[str, ...], ...]

    @cached_property
    def matcher(self) -> Matcher:
        """The match keys of every name and alias, entry `i` being `types[i]`, then
        `verbs[i - len(types)]`. Built on the first offer past the cap, so a namespace
        whose terms all fit never folds a spelling for it."""
        names = [*(t.name for t in self.types), *self.verbs]
        keys: list[MatchKey] = []
        for i, (name, aliases) in enumerate(zip(names, self.all_aliases, strict=True)):
            folds: dict[tuple[str, ...], str] = {}
            for spelling, alias in ((name, ""), *((a, a) for a in aliases)):
                if tokens := fold_tokens(spelling):
                    folds.setdefault(tokens, alias)
            keys.extend(MatchKey(tokens, False, i, alias) for tokens, alias in folds.items())
        return Matcher(keys)

    @cached_property
    def by_name(self) -> Mapping[str, OfferedType]:
        return {t.name: t for t in self.types}


class Offer(NamedTuple):
    """What one input is offered, at most the cap of each kind."""

    types: tuple[OfferedType, ...]
    verbs: tuple[str, ...]
    # Ordered by the input (past the cap): the block goes with the input, not into the
    # system prompt every input of the namespace shares.
    per_input: bool = False


NOTHING: Final = Offerable((), (), ())
NO_OFFER: Final = Offer((), ())


def build(
    types: Iterable[tuple[str, str, Sequence[str], str]],
    verbs: Iterable[tuple[str, Sequence[str]]],
) -> Offerable:
    """The offerable terms, from each type as (name, description, aliases, parent type) and
    each verb as (name, aliases), every alias in stored order."""
    typed = sorted(types)
    named = sorted(verbs)
    return Offerable(
        types=tuple(
            OfferedType(name, description, tuple(aliases[:ALIASES_SHOWN]), parent)
            for name, description, aliases, parent in typed
        ),
        verbs=tuple(name for name, _ in named),
        all_aliases=(*(tuple(t[2]) for t in typed), *(tuple(v[1]) for v in named)),
    )


def offer(snap: OntologySnapshot, text: str, cap: int = OFFERED_ONTOLOGY_NAMES) -> Offer:
    """What an input of `text` is offered: every type and verb in name order while both
    fit `cap`, else the input's own offer (the module's docstring), `cap` of each. Nothing
    without an accepted type: the prompt takes no block without one. O(len(text)) past the
    cap, reading the text up to `MATCH_TEXT_CHARS`."""
    able = snap.offerable
    if not able.types:
        return NO_OFFER
    if len(able.types) <= cap and len(able.verbs) <= cap:
        return Offer(able.types, able.verbs)
    count = len(able.types)
    named_types: list[str] = []
    named_verbs: list[str] = []
    for m in able.matcher.scan(match_text(text)).found:  # in text order
        if m.entry < count:
            named_types.append(able.types[m.entry].name)
        else:
            named_verbs.append(able.verbs[m.entry - count])
    # The named types' parent types follow them, each type's nearest first.
    above = [p for name in named_types for p in snap.types.chain(name)[1:]]
    first = list(dict.fromkeys([*named_types, *above]))[:cap]
    types = _then_by_name(first, (t.name for t in able.types), cap)
    return Offer(
        types=tuple(able.by_name[name] for name in types),
        verbs=tuple(_then_by_name(named_verbs[:cap], able.verbs, cap)),
        per_input=True,
    )


def _then_by_name(first: list[str], every: Iterable[str], cap: int) -> list[str]:
    """`first`, then the names of `every` (in name order) it does not hold, `cap` in all."""
    out = list(first)
    taken = set(first)
    for name in every:
        if len(out) >= cap:
            break
        if name not in taken:
            out.append(name)
    return out
