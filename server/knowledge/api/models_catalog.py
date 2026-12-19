"""Wire models of a source card: the admin description and tags of a document source or a
repository document set (`knowledge.source.add`, `.update`, `.list`, `.inspect` and
`code.repo.set_documents`; docs/features/knowledge.md, Source cards)."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from server.knowledge.domain.catalog_card import (
    DESCRIPTION_MAX,
    ITEM_CARD_ENTRIES_MAX,
    ITEM_DESCRIPTION_MAX,
    ITEM_KEY_MAX,
    ITEM_KEY_RE,
    REPO_ITEM_KEY_RE,
    TAG_CHARS_MAX,
    TAGS_MAX,
    SourceAuthority,
    hidden_char,
)


def _key(key: str, shape: re.Pattern[str], form: str) -> str:
    """An item key of its shape. It is stored and answered as sent, so it holds no character
    a reader cannot see: the lint reads only the texts."""
    if not shape.fullmatch(key):
        raise ValueError(f"an item key is {form}, its id holding no space")
    if hidden := hidden_char(key, prose=False):
        raise ValueError(
            f"an item key holds no control character or character that renders as nothing "
            f"({hidden})"
        )
    return key


CardTag = Annotated[str, StringConstraints(min_length=3, max_length=TAG_CHARS_MAX)]
# The shape is checked after the bounds, not as a schema pattern: a pattern on a map's key
# turns the map's schema into pattern properties, which the SDKs' types do not take.
ItemKey = Annotated[
    str,
    StringConstraints(min_length=3, max_length=ITEM_KEY_MAX),
    AfterValidator(lambda key: _key(key, ITEM_KEY_RE, "<type>:<id>")),
]
RepoItemKey = Annotated[
    str,
    StringConstraints(min_length=3, max_length=ITEM_KEY_MAX),
    AfterValidator(lambda key: _key(key, REPO_ITEM_KEY_RE, "path:<directory>")),
]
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
    # Findings on the stored card, and this call's advice; to a namespace admin only. A
    # list names the description's alone; inspect and a card write add the item
    # descriptions'.
    card_lint: list[CardLintFinding] | None = None
    # The admin's grade of the source: primary, authoritative, corroborating or unrated.
    authority: SourceAuthority = "unrated"
    # Whether some of the source's copies may not carry the card's tags yet: a card edit
    # reaches every copy over the next governance passes. Any card edit sets it, one that
    # changes no tag too, until a pass has scanned the copies again. A list and
    # inspect answer it for a source shown to every reader of its namespace; None for a
    # mirrored source, in a card write's answer and when it could not be read.
    tags_pending: bool | None = None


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
