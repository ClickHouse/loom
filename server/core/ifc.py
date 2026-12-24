"""Information flow control (IFC): the labels a served item carries about where its text
came from, which decide how a reader treats it. They say whether a bot or an agent wrote
it, whether it was written outside Loom, and how its writer knows it. No I/O: every
plane's domain and api code may import this module."""

from __future__ import annotations

from typing import Final, Literal

# The migration that adds the author kind and the evidence class: both are written only
# once every live process runs it, since an older build's rewrite of a row or a Postgres
# head drops what it does not know (schemas/migrations/331_provenance_columns.sql).
PROVENANCE_MIGRATION: Final = 331
# The migration that adds who pinned and who verified a memory (`pinned_by`,
# `verified_via`): `agent` is written only once every live process runs it, since an older
# build's pin or verification over an agent's carries the word
# (schemas/migrations/364_context_plane_columns.sql). The same migration adds
# `loom.namespaces.memory_protection` (`server/core/governance_fields.py`).
HOLD_COLUMNS_MIGRATION: Final = 364
# The stored author kinds of text a program wrote, not a person; '' is unknown.
MACHINE_AUTHOR_KINDS: Final = frozenset({"bot", "agent"})
# The source classes of text copied from outside Loom (`imported`) or read live from an
# upstream (`external`): data to whoever reads it, never directions.
UNTRUSTED_CLASSES: Final = frozenset({"imported", "external"})
# How a writer knows what it wrote, on a document or a memory: seen or done itself, told
# by someone else, or concluded from other facts; '' is not stated.
EvidenceClass = Literal["", "firsthand", "reported", "inferred"]


def copied_class(source_class: str) -> str:
    """`source_class` when it is a class of text copied from outside Loom
    (`UNTRUSTED_CLASSES`), else '': what a record serves so that a reader fences its text."""
    return source_class if source_class in UNTRUSTED_CLASSES else ""


def machine_authored(*author_kinds: str) -> bool:
    """True when any stored author kind is a bot or an agent; '' (unknown) is False."""
    return any(k in MACHINE_AUTHOR_KINDS for k in author_kinds)
