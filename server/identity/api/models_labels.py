"""The label settings `namespace.register` and `collection.settings_set` share: the five
fields, the dry run's counts and the settings as a reader reads them back
(docs/architecture/labels.md)."""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import BaseModel, Field, StringConstraints

from server.core.naming import NAMESPACE_MAX_LEN
from server.operations.base import LEDGER_HIDDEN, MCP_HIDDEN

# The label fields, in the order the server stores and the refusals name them.
LABEL_FIELDS: Final = (
    "default_label",
    "working_for",
    "declassify_role",
    "label_person_writes",
    "declassify_review",
)
# The most namespaces a default label names, and the most bots a working namespace works for.
# not a setting: the request schema's bound on `default_label` and `working_for`
LABEL_NAMES_MAX: Final = 16
# The most admins losing a namespace's administration a dry run names.
# not a setting: the dry run's wire bound on `admins_losing`
ADMINS_NAMED_MAX: Final = 20
# The most grant holders a dry run judges one by one, each a read of what that person reads.
# not a setting: `persons_judged`'s wire description states it
PERSONS_JUDGED_MAX: Final = 200
# The longest bot name `working_for` takes.
# not a setting: the request schema's bound on a bot name
BOT_NAME_MAX: Final = 64

LabelNamespaceName = Annotated[str, StringConstraints(min_length=1, max_length=NAMESPACE_MAX_LEN)]
BotName = Annotated[str, StringConstraints(min_length=1, max_length=BOT_NAME_MAX)]

DefaultLabelField = Annotated[
    list[LabelNamespaceName] | None,
    LEDGER_HIDDEN,
    Field(
        default=None,
        max_length=LABEL_NAMES_MAX,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "The namespaces every row here is labelled with: a reader is served its rows only "
            f"while it reads each of them too. At most {LABEL_NAMES_MAX}; [] clears it and "
            "null keeps it. An org admin's change, answered first by a dry run whose "
            "`preview_sha256` confirms it; refused on MCP."
        ),
    ),
]
WorkingForField = Annotated[
    list[BotName] | None,
    Field(
        default=None,
        max_length=LABEL_NAMES_MAX,
        json_schema_extra=MCP_HIDDEN,
        description=(
            f"The bots this namespace works for, at most {LABEL_NAMES_MAX}: their writes from "
            "what they read here carry its default label in place of the namespace. Needs a "
            "default label; [] clears it and null keeps it. An org admin's change, confirmed "
            "like `default_label`; refused on MCP."
        ),
    ),
]
DeclassifyRoleField = Annotated[
    str | None,
    Field(
        default=None,
        max_length=140,
        pattern=r"^(admin|group:[A-Za-z0-9._:@-]{1,128})$",
        json_schema_extra=MCP_HIDDEN,
        description=(
            "Who may declassify labelled rows here: `admin` (the default), or on a collection "
            "`group:<id>` for a group that reads it. Null keeps it; refused on MCP."
        ),
    ),
]
LabelPersonWritesField = Annotated[
    bool | None,
    Field(
        default=None,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "Label people's writes in this namespace or collection from their runs' reads "
            "too. Default unchanged (off); refused on MCP."
        ),
    ),
]
DeclassifyReviewField = Annotated[
    bool | None,
    Field(
        default=None,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "List labelled rows written here for review by who may declassify them. Default "
            "unchanged (off); refused on MCP."
        ),
    ),
]


class LabelPreview(BaseModel):
    """What a change of the default label or of the bots it works for does to who reads.

    The counts are never covered by `preview_sha256`, so rows written since the dry run
    never refuse its confirm."""

    grant_holders: int = Field(
        description=(
            "People who hold a grant on the namespace, directly or through a group; a bot "
            "or an agent is not one."
        )
    )
    persons_judged: int = Field(
        description=(
            "Of them, those judged. A change that adds a namespace to the label judges at "
            f"most {PERSONS_JUDGED_MAX} one by one, the caller and then admins first; any "
            "other judges every one with no read, since nobody loses reach. Below "
            "`grant_holders`, more may lose reach than `persons_losing` counts."
        )
    )
    persons_losing: int = Field(
        description=(
            "Of those judged, those who read every namespace of the stored default label "
            "and not every one of the new label."
        )
    )
    groups_losing: int = Field(
        description=(
            "Groups granted on the namespace that read every namespace of the stored default "
            "label and not every one of the new label."
        )
    )
    rows_withheld: int = Field(
        default=0,
        description=(
            "Estimated rows the change withholds: those written from a namespace the default "
            "label drops, or from one everyone reads once the public reaches the namespace."
        ),
    )
    admins_losing: list[str] = Field(
        default_factory=list,
        max_length=ADMINS_NAMED_MAX,
        description=(
            "The namespace's admins among the people losing it, who lose its administration "
            f"too; sorted, at most {ADMINS_NAMED_MAX}."
        ),
    )
    admins_losing_total: int = Field(default=0, description="How many admins lose it.")
    caller_keeps: bool = Field(
        default=True,
        description=(
            "False when the caller is among the people losing it. A change names only "
            "namespaces the caller reads, so false means the caller's reach changed during "
            "the call."
        ),
    )
    working_for_rows: int | None = Field(
        default=None,
        description=(
            "Live rows of the namespace and its shadow under the caller's label scope, "
            "counted whatever read scope serves them, which the bots in `working_for` read "
            "in their runs for people; null unless `working_for` changes to a non-empty list."
        ),
    )
    working_for_rows_not_by_named_bots: int | None = Field(
        default=None,
        description=(
            "Of them, those the named bots did not write themselves; every typed record "
            "counts, since a record keeps no writer. Null unless `working_for` changes to a "
            "non-empty list."
        ),
    )
    working_for_delegators_without_grant: int | None = Field(
        default=None,
        description=(
            "People whose live consent lets a named bot read as them and who hold no grant "
            "on the namespace under the name they consented with; null unless `working_for` "
            "changes to a non-empty list."
        ),
    )
    working_for_delegators_capped: bool = Field(
        default=False,
        description="True when more people consented than one dry run reads: a lower bound.",
    )
    preview_sha256: str = Field(
        default="",
        description="Send it back to confirm the change; '' on the answer that wrote it.",
    )


class LabelSettingsOut(BaseModel):
    """The namespace's label settings, as the caller may read them."""

    default_label: list[str] = Field(
        default_factory=list, description="The default label's namespaces the caller reads."
    )
    default_label_hidden: int = Field(
        default=0, description="How many other namespaces it names, never named."
    )
    working_for: list[str] = Field(default_factory=list, description="The bots it works for.")
    declassify_role: str = Field(default="admin", description="Who may declassify its rows.")
    label_person_writes: bool = Field(
        default=False,
        description="Whether people's writes here are labelled from their run's reads too.",
    )
    declassify_review: bool = Field(
        default=False,
        description=(
            "Whether labelled rows written here are listed for review by who may declassify them."
        ),
    )


LabelPreviewField = Annotated[
    LabelPreview | None,
    Field(
        default=None,
        description=(
            "The counts of a change of `default_label` or `working_for`: the dry run's, with "
            "the `preview_sha256` that confirms it, or the confirmed change's. Null when the "
            "call changes neither."
        ),
    ),
]
LabelSettingsReadField = Annotated[
    LabelSettingsOut | None,
    Field(
        default=None,
        description=(
            "The label settings; null when each holds its default, or when they could not "
            "be read, which the answer's degraded notes name (label_settings_unread)."
        ),
    ),
]
LabelSettingsWrittenField = Annotated[
    LabelSettingsOut | None,
    Field(
        default=None,
        description=(
            "The label settings as this call stores them (a dry run: as stored now) when it "
            "sends a label field; null when it sends none or each holds its default."
        ),
    ),
]

__all__ = [
    "ADMINS_NAMED_MAX",
    "LABEL_FIELDS",
    "LABEL_NAMES_MAX",
    "PERSONS_JUDGED_MAX",
    "DeclassifyReviewField",
    "DeclassifyRoleField",
    "DefaultLabelField",
    "LabelPersonWritesField",
    "LabelPreview",
    "LabelPreviewField",
    "LabelSettingsOut",
    "LabelSettingsReadField",
    "LabelSettingsWrittenField",
    "WorkingForField",
]
