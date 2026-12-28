"""The alias map prune another plane runs: the decision purge removes from the alias map,
its blocking keys, the degree rows and the one-time pass's entries the names only the rows
it purges projected, by the statements a user erasure's `entity_names.prune` runs
(`steps_memory.prune_names`)."""

from __future__ import annotations

from server.erasure.store.steps_memory import PRUNED_TABLES, EntityNamesLeft, prune_names

__all__ = ["PRUNED_TABLES", "EntityNamesLeft", "prune_names"]
