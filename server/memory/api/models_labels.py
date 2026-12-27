"""The fields a labelled write takes and answers (docs/architecture/labels.md).

A write that stores content (`memory.set`, `memory.pin`, `knowledge.upsert`, the
working-memory writes) may say what it came from beyond what its run recorded: a run it
derives from (`derived_from_run`) and the namespaces of content its run did not record
(`labels`, `[]` for content from outside Loom). The answer says whether the server computed
the write's label (`label_checked`) and the namespaces it names (`input_namespaces`).

A write drawn from per-item reads (mirrored documents, each read through its own access
list) asks how it is stored (`per_item_outcome`, `PerItemOutcomeField`, at the top level of
its input), and each row it stores answers how it was (`PerItemRow`): kept in the writer's
own scope (`withheld` with `kept_in`), stored for the target's readers that every item's
list admits (`withheld_from_readers`, or `withheld` without `kept_in` when they could not be
counted), or neither when every reader is admitted. The answer's `applied`
(`PerItemApplied`) says when the outcome asked for was served otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Final

from pydantic import BaseModel, Field, StringConstraints

from server.core.naming import NAMESPACE_MAX_LEN
from server.core.read_envelope import Applied
from server.memory.domain.labels import Outcome, Route, WithheldReason
from server.operations.base import MCP_HIDDEN

# not a setting: the wire contract's bound on the references one memory write may cite,
# the default of the documents' `knowledge_derived_from_max`
DERIVED_FROM_REFS_MAX: Final = 50
# not a setting: the wire contract's bound on the namespaces `labels` may name,
# write_label_max_namespaces' upper bound
LABELS_MAX: Final = 64

LabelName = Annotated[str, StringConstraints(min_length=1, max_length=NAMESPACE_MAX_LEN)]
# 'memory:<namespace>/<key>' or 'knowledge:<namespace>/<source_uri>'.
DerivedRef = Annotated[
    str,
    StringConstraints(
        min_length=10, max_length=1024, pattern=r"^(memory|knowledge):[^/\s]{1,128}/\S.*$"
    ),
]
# The items a write cites as what its content came from: each one the writer reads joins
# the label. One definition for every op and entry that takes `derived_from`.
DerivedFrom = Annotated[
    list[DerivedRef] | None,
    Field(
        max_length=DERIVED_FROM_REFS_MAX,
        examples=[["memory:notes/plan"]],
        json_schema_extra=MCP_HIDDEN,
        description=(
            "Items this write was derived from, as memory:<namespace>/<key> or "
            "knowledge:<namespace>/<source_uri>; each one the writer reads joins the label. "
            "Default none."
        ),
    ),
]


class LabelFields(BaseModel):
    """What a write declares it came from, beside what its run recorded."""

    derived_from_run: str = Field(
        default="",
        max_length=128,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "A run whose recorded reads this write derives from; they join its label. Default none."
        ),
    )
    labels: list[LabelName] | None = Field(
        default=None,
        max_length=LABELS_MAX,
        description=(
            "Source namespaces beyond the run's reads; [] for content from outside Loom. "
            "Default none."
        ),
    )
    derived_from_complete: bool = Field(
        default=False,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "From a bot registered to declare derivations: build the label from the "
            "write's declarations alone; refused 422 declares_derivation_required from "
            "any other writer. Default false."
        ),
    )


class LabelReply(BaseModel):
    """Whether the server computed the write's label, and what the stored label names."""

    label_checked: bool | None = Field(
        default=None,
        description=(
            "True when the server computed this write's label; null from a server that does "
            "not check labels."
        ),
    )
    input_namespaces: list[str] = Field(
        default_factory=list,
        description=(
            "Namespaces the label of the stored row names; empty when the write stored it "
            "in the namespace itself, or stored no row (a merge, a restatement or a dry run)."
        ),
    )


# --- Writes drawn from per-item reads ------------------------------------------------------

# The routes a kept or labelled answer offers, at most.
# not a setting: the size of a wire list, fixed by the routes there are
WAYS_FORWARD_MAX: Final = 8
# The items one answer names, at most: the most `write_label_max_items` may be set to; the
# answer names the first `write_label_max_items` of them and counts them all.
# not a setting: the size of a wire list, fixed by the setting's ceiling
WITHHELD_ITEMS_MAX: Final = 512

# What an agent relays for each (outcome, reason) of a row not stored for every reader of its
# target: it names no item and no count.
WITHHELD_MESSAGES: Final[Mapping[tuple[str, str], str]] = MappingProxyType(
    {
        ("kept", "derived_from_mirror"): (
            "Kept in your own scope: it draws on items that not every reader of the target "
            "may open. kept_in says where."
        ),
        ("kept", "per_item_label_too_wide"): (
            "Kept in your own scope: it draws on more restricted items than one shared row "
            "may carry. kept_in says where."
        ),
        ("withheld", "per_item_label_too_wide"): (
            "Stored in your own scope and served to you alone: it draws on more restricted "
            "items than one shared row may carry."
        ),
        ("labelled", "derived_from_mirror"): (
            "Stored for the target's readers that every item's list admits; readers the "
            "lists do not admit will not read it."
        ),
    }
)


class PerItemOutcomeField(BaseModel):
    """How a write stores content drawn from per-item reads; a write of many rows applies
    it to every one."""

    per_item_outcome: Outcome = Field(
        default="auto",
        description=(
            "For content drawn from restricted items: auto, labelled for the items' "
            "readers, or kept in your own scope. Default auto."
        ),
    )


class WayForward(BaseModel):
    """One thing the writer, or an admin, can do about a row not stored for every reader."""

    route: Route = Field(description="The way forward.")
    change: str | None = Field(
        default=None,
        description="The setting and value the route sends, as name=value; null for a link.",
    )
    link: str | None = Field(
        default=None, description="The dashboard page the route opens; null for a change."
    )


class KeptIn(BaseModel):
    """Where a kept or withheld row is stored."""

    namespace: str = Field(description="The namespace that holds the row.")
    user_id: str = Field(description="The user the row is stored under.")


class SharedUnchanged(BaseModel):
    """The shared version of a memory key a kept write left as it was."""

    memory_id: str = Field(description="The shared version's memory id.")
    key: str = Field(description="Its key.")


class Withheld(BaseModel):
    """Why a stored row is not served to every reader of its target."""

    reason: WithheldReason = Field(
        description=(
            "derived_from_mirror: drawn from restricted items; per_item_label_too_wide: from "
            "more of them than one shared row carries."
        )
    )
    message: str = Field(description="What to tell the user; it names no item and no count.")
    kept_in: KeptIn | None = Field(
        default=None,
        description="Where the row is kept; set on a kept or withheld row, null on a labelled one.",
    )
    ways_forward: list[WayForward] = Field(
        default_factory=list,
        max_length=WAYS_FORWARD_MAX,
        description="What the writer, or an admin, can do about it.",
    )
    items: list[str] | None = Field(
        default=None,
        max_length=WITHHELD_ITEMS_MAX,
        description=(
            "The first write_label_max_items items, as derived_from names them; only for a "
            "caller every item's list admits."
        ),
    )
    items_total: int | None = Field(
        default=None, description="How many items the row carries; set with items."
    )
    shared_unchanged: SharedUnchanged | None = Field(
        default=None,
        description=(
            "For a kept memory, the key's shared version, which it left as it was for its "
            "other readers; null when there is none, and for a document or a block."
        ),
    )


class PerItemRow(BaseModel):
    """How one stored row drawn from per-item reads was stored."""

    withheld: Withheld | None = Field(
        default=None,
        description=(
            "Set on a row not stored for every reader of its target: kept in your own scope, "
            "served to its writer alone, or stored for the readers its items admit when they "
            "could not be counted."
        ),
    )
    withheld_from_readers: int | None = Field(
        default=None,
        description=(
            "How many readers of the target the items' access lists leave out; absent when none is."
        ),
    )


class PerItemApplied(BaseModel):
    """The outcome a write asked for, when it was served otherwise."""

    applied: list[Applied] | None = Field(
        default=None,
        description=(
            "Set when per_item_outcome was served otherwise: kept asked by a writer with no "
            "person is stored labelled."
        ),
    )
