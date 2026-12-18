"""Wire models of a source card: the admin description and tags of a document source or a
repository document set (`knowledge.source.add`, `.update`, `.list`, `.inspect` and
`code.repo.set_documents`; docs/features/knowledge.md, Source cards)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from server.knowledge.domain.catalog_card import (
    DESCRIPTION_MAX,
    ITEM_CARD_ENTRIES_MAX,
    ITEM_DESCRIPTION_MAX,
    ITEM_KEY_MAX,
    TAG_CHARS_MAX,
    TAGS_MAX,
    SourceAuthority,
)

CardTag = Annotated[str, StringConstraints(min_length=3, max_length=TAG_CHARS_MAX)]
ItemKey = Annotated[str, StringConstraints(min_length=3, max_length=ITEM_KEY_MAX)]
ItemText = Annotated[str, StringConstraints(max_length=ITEM_DESCRIPTION_MAX)]


class CardLintFinding(BaseModel):
    # A lint rule, such as agent_phrase or missing_date_meaning.
    rule: str
    # refuse: the text is not saved, or not served once stored; advise: saved as it is.
    action: Literal["refuse", "advise"]
    # The field: description, item_descriptions.<key>, tags[<i>] or item_tags.<key>[<i>].
    field: str
    # The matched word, phrase, prefix or host; never the whole text.
    detail: str


class SourceCardSummary(BaseModel):
    # The admin's description; None when none is set or a refusing finding holds now.
    description: str | None = None
    # The admin's tags of the source.
    tags: list[str] = Field(default_factory=list)
    # Item descriptions by item key; inspect, to a namespace admin only.
    item_descriptions: dict[str, str] | None = None
    # Item tags by item key; inspect, to a namespace admin only.
    item_tags: dict[str, list[str]] | None = None
    # Findings on the stored card, and this call's advice; to a namespace admin only.
    card_lint: list[CardLintFinding] | None = None
    # The admin's grade of the source: primary, authoritative, corroborating or unrated.
    authority: SourceAuthority = "unrated"


# The card fields of `knowledge.source.add` and `.update`: None keeps a field.
CardDescriptionField = Annotated[
    str | None,
    Field(
        max_length=DESCRIPTION_MAX,
        description="What the source holds, what its dates mean and where it stops, at most "
        "500 characters; '' clears it and null keeps it.",
    ),
]
CardTagsField = Annotated[
    list[CardTag] | None,
    Field(
        max_length=TAGS_MAX,
        description="The admin's tags of the source, at most 8, each <prefix>:<value>; [] "
        "clears them and null keeps them.",
    ),
]
ItemDescriptionsField = Annotated[
    dict[ItemKey, ItemText] | None,
    Field(
        max_length=ITEM_CARD_ENTRIES_MAX,
        fail_fast=True,
        description="Item descriptions by item key such as channel:<id>, each at most 300 "
        "characters; '' removes one and null keeps all.",
    ),
]
ItemTagsField = Annotated[
    dict[ItemKey, Annotated[list[CardTag], Field(max_length=TAGS_MAX)]] | None,
    Field(
        max_length=ITEM_CARD_ENTRIES_MAX,
        fail_fast=True,
        description="An item's tags by item key such as channel:<id>, at most 8 each; [] "
        "removes an item's and null keeps all.",
    ),
]
AuthorityField = Annotated[
    SourceAuthority | None,
    Field(
        description="How far readers may rely on the source: primary, authoritative, "
        "corroborating or unrated (the default); null keeps it.",
    ),
]
