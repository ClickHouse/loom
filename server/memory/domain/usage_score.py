"""How much a memory helped: its write-time base plus what readers reported of it.

Use, citations and evidence count for a memory, harm against it, and being shown counts for
nothing. The usage fold writes the score (`usage_fold._targets`); `memory.list` by score, the
stack's recent section and `memory.instructions_plan` order by it, and the search leg's
reinforcement boost decays it."""

from __future__ import annotations

from typing import Final

from server.settings import settings

# The migration every live process runs before the fold folds every memory's totals again,
# into `loom.memory_folds` (schemas/migrations/533_memory_folds.sql): an older build folds
# into `loom.memory_reinforcement` alone, so until then the new table holds an older score
# for a memory that build folded after this build's first boot.
FOLD_MIGRATION: Final = 533
# What the fold's saved cursor ends with once that pass over every memory started. An older
# build's own mark is a different string, which this build keeps as it found it.
FOLD_MARK: Final = "helped-1:memory"

_UINT32_MAX: Final = 2**32 - 1  # not a setting: the most the UInt32 column holds


def used_weight() -> int:
    """What one `used` event is worth, in evidence events (settings)."""
    return max(0, int(settings.memory_used_reinforcement_weight))


def cited_weight() -> int:
    """What one `used_cited` event (memory.ask's own credit for a key its answer cited) is
    worth. None (the default) = the `used` weight; an explicit 0 records the self-credit
    without letting it rank."""
    raw = settings.memory_used_cited_reinforcement_weight
    return used_weight() if raw is None else max(0, int(raw))


def harm_weight() -> int:
    """What one `harm` event takes away. None (the default) = the `used` weight, so the loop
    is symmetric; an explicit 0 counts harm without charging it."""
    raw = settings.memory_harm_reinforcement_weight
    return used_weight() if raw is None else max(0, int(raw))


def helped(used: int, cited: int, evidence: int, harm: int, base: int) -> int:
    """The score of a memory written at `base`. Harm cancels what readers reported and never
    takes the score below the base, so a harmed memory falls back to its relevance."""
    gain = used_weight() * used + cited_weight() * cited + evidence - harm_weight() * harm
    return min(max(base, base + gain), _UINT32_MAX)


def helped_sql() -> str:
    """The score as last folded, in a statement that joins `usage_counters.folded_join`. A
    pinned row reads at its base: use moves it neither up nor down."""
    base = "memory.reinforcement_count"
    return f"if(memory.pinned, {base}, greatest({base}, ifNull(usage_helped, 0)))"
