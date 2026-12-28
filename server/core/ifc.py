"""Information flow control (IFC): the labels a served item carries about where its text
came from, which decide how a reader treats it. They say whether a bot or an agent wrote
it, whether it was written outside Loom and how its writer came by it (`source_class`), how
its writer knows it, and who the namespace that stores it declares may read it
(`audience_label`). Each is built from stored fields only, never from the item's text. No
I/O: every plane's domain and api code may import this module."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Literal, TypedDict

from pydantic import BaseModel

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
# The audience label of a namespace granted to the public principal: anyone may read it.
PUBLIC: Final = "public"
# The audience label of a namespace every member of the org reads.
INTERNAL: Final = "internal"
# The audience label of a namespace that declares no wider audience than its members:
# MCP leaves it unsaid.
DEFAULT_LABEL: Final = "members"
# The audience label of a derived shadow, or of a namespace whose settings carry a default
# label: its rows are served only to readers of every namespace of their label.
LABELLED: Final = "labelled"
# The audience label of a restricted namespace is this prefix and the namespace's name.
RESTRICTED_PREFIX: Final = "restricted:"
# The audience label of a person's own collection, a row kept for one user, or an item
# only the asker or its writer may read.
PERSONAL: Final = "personal"
# The audience label of an item read through its own access list: a mirror's, and a live
# source's operation read with no audience that narrows the read, which its card lists to
# the roles and subjects it admits.
ITEM_ACCESS: Final = "item_access"
# What a label names for a stored field Loom could not read (an audience label) or an
# item that names none (a source class of ''), and what a use guidance names for a row
# that stores no class Loom knows. As a source class it names none: the prompt fence
# reads a record of it by the record that holds it.
UNKNOWN: Final = "unknown"


def copied_class(source_class: str) -> str:
    """`source_class` when it is a class of text copied from outside Loom
    (`UNTRUSTED_CLASSES`), else '': what a record serves so that a reader fences its text."""
    return source_class if source_class in UNTRUSTED_CLASSES else ""


def machine_authored(*author_kinds: str) -> bool:
    """True when any stored author kind is a bot or an agent; '' (unknown) is False."""
    return any(k in MACHINE_AUTHOR_KINDS for k in author_kinds)


class IfcLabel(BaseModel):
    """A served item's information-flow label."""

    # `asserted` for a writer's own content; `derived`, `external` or `imported` as the
    # writer declared, `imported` too for a document that stores none; `unknown` for an
    # item that names none.
    source_class: str
    # The audience the namespace that stores the item declares.
    audience_label: str
    # True when a stored field says a program, not a person, wrote the item's text.
    machine_authored: bool


class ItemMeta(BaseModel):
    """A served item's `_meta`."""

    ifc: IfcLabel


def ifc_of(source_class: str, audience_label: str, machine: bool) -> ItemMeta:
    """The `_meta` of an item with these stored fields."""
    return ItemMeta(
        ifc=IfcLabel(
            source_class=source_class or UNKNOWN,
            audience_label=audience_label,
            machine_authored=machine,
        )
    )


class ResultItemLabel(TypedDict):
    """One served item of a tool result's label."""

    # A hit's ref, or a fetched document's address.
    ref: str
    # The namespace the reply names for the item.
    namespace: str
    source_class: str
    audience_label: str
    machine_authored: bool


def result_label(items: Sequence[ResultItemLabel], unlabelled: int) -> dict[str, Any]:
    """A tool result's label: every distinct source class and audience label of its
    `items`, whether any of them is machine-authored, each item's label in reply order,
    and how many other items the reply serves with no label (`unlabelled`)."""
    return {
        "source_classes": sorted({i["source_class"] for i in items}),
        "audience_labels": sorted({i["audience_label"] for i in items}),
        "machine_authored": any(i["machine_authored"] for i in items),
        "items": list(items),
        "unlabelled": unlabelled,
    }


__all__ = [
    "DEFAULT_LABEL",
    "HOLD_COLUMNS_MIGRATION",
    "INTERNAL",
    "ITEM_ACCESS",
    "LABELLED",
    "MACHINE_AUTHOR_KINDS",
    "PERSONAL",
    "PROVENANCE_MIGRATION",
    "PUBLIC",
    "RESTRICTED_PREFIX",
    "UNKNOWN",
    "UNTRUSTED_CLASSES",
    "EvidenceClass",
    "IfcLabel",
    "ItemMeta",
    "ResultItemLabel",
    "copied_class",
    "ifc_of",
    "machine_authored",
    "result_label",
]
