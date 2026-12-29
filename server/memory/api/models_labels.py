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

A person who may publish such a row to its target's readers whatever the items' lists admit
sends `disclosure` (`DisclosureFields`) from the dashboard: first as a dry run, answered
with `disclosure_preview` (`DisclosureAnswer`), then with its `preview_sha256`.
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


# --- Disclosure ----------------------------------------------------------------------------

# The items one disclosure names at most: the most `kept_label_max_items` may be set to,
# so a row or write any limit allows can be disclosed whole.
# not a setting: the size of a wire list, fixed by the setting's ceiling
DISCLOSE_ITEMS_MAX: Final = 4_096
# A dry run's `preview_sha256`, as every op that confirms one takes it.
PREVIEW_SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"


class Disclosure(BaseModel):
    """A person's publication of a row to readers its items' lists do not admit.

    It names the namespace the row is written in and, to confirm, the items the dry run
    named."""

    target: LabelName = Field(
        description="The namespace the row is published to: where it is written."
    )
    disclose_items: list[Annotated[str, StringConstraints(min_length=1, max_length=2048)]] = Field(
        default_factory=list,
        max_length=DISCLOSE_ITEMS_MAX,
        description=(
            "The items the dry run's disclosure_preview named, to confirm; empty for the dry run."
        ),
    )


class DisclosurePreview(BaseModel):
    """What a disclosure would widen: the items it publishes and who would read them."""

    items: list[str] | None = Field(
        default=None,
        description="The items, as derived_from names them; only for a caller every item's "
        "list admits.",
    )
    item_count: int = Field(description="How many items the disclosure publishes.")
    target_readers: int | None = Field(
        default=None,
        description="The people who read the target; null when there are too many to count.",
    )
    newly_reading: int | None = Field(
        default=None,
        description="Readers of the target whom some item's list leaves out, who would read "
        "it; null when the readers are not counted.",
    )
    readers_over: int | None = Field(
        default=None,
        description="Set when the target has more readers than a preview counts: the bound.",
    )
    preview_sha256: str = Field(
        description="Send it back with the same call, without dry_run, to confirm."
    )


class DisclosureFields(BaseModel):
    """A person's disclosure of a write or a row, from the dashboard: the call with
    `dry_run: true` previews it; the same call with the preview's `preview_sha256`
    confirms it. A call with neither previews it too, but a build before disclosure stores
    that call as a write, so a client sends `dry_run`. Neither field is served on MCP, and
    memory.pin, which takes memory.set's input, refuses both."""

    disclosure: Disclosure | None = Field(
        default=None,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "Publish the row to its target's readers past its items' lists: a person's "
            "dashboard decision, previewed with dry_run first; memory.set and "
            "memory.update_by_id only. Default none."
        ),
    )
    preview_sha256: str | None = Field(
        default=None,
        pattern=PREVIEW_SHA256_PATTERN,
        examples=["0" * 64],
        json_schema_extra=MCP_HIDDEN,
        description=(
            "The disclosure dry run's preview_sha256, to confirm it; memory.set and "
            "memory.update_by_id only."
        ),
    )


class DisclosureAnswer(BaseModel):
    """A disclosure dry run's answer."""

    disclosure_preview: DisclosurePreview | None = Field(
        default=None, description="Set on a disclosure's dry run: what it would publish."
    )


def disclosure_sent(input: object) -> tuple[str, ...]:
    """The disclosure fields a call sent: only a person gives them, so MCP refuses a call
    that sends one (`Operation.person_fields`)."""
    return tuple(
        name for name in ("disclosure", "preview_sha256") if getattr(input, name, None) is not None
    )


def no_disclosure(input: object) -> bool:
    """Whether a call names no `disclosure` (`Operation.keeps_answer`): only a person's own
    dashboard session discloses, which the handler alone checks with the rights over each
    item and the target, so a keyed disclosure keeps no stored answer, its preview
    included, and one sent again is decided again."""
    return getattr(input, "disclosure", None) is None
