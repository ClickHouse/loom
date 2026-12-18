"""Source-profile rule kinds (docs/architecture/source-governance.md#profile-rows): rows
of a source's rule table that configure what is derived from its items (references,
facets, machine blocks, boilerplate, trust, the profile row) and never keep an item out.
The exclusion readers skip them in SQL (`server/knowledge/store/source_rules.py`). Pure:
no I/O."""

from __future__ import annotations

from typing import Final

# Never joins source_rules.RULE_KINDS: a rule of that list deletes the items it matches
# for good, a profile rule changes only what is derived from them.
PROFILE_RULE_KINDS: Final = (
    "reference",
    "facet",
    "machine_block",
    "boilerplate",
    "trust",
    "profile",
)
PROFILE_RULE_PREFIX: Final = "p_"  # p_<kind>_<id>; p_profile for the options row


def is_profile_kind(kind: str) -> bool:
    return kind in PROFILE_RULE_KINDS
