"""Identity decisions people make about stored entity names (`loom.entity_decisions`,
docs/architecture/storage-layout.md)."""

from __future__ import annotations

from typing import Final

# The decisions a person makes; `upgrade_separated` and `pass_summary` rows are the
# one-time pass's and change no read.
PERSON_KINDS: Final = ("same", "different", "not_entity")
