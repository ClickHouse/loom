"""Document values the knowledge handlers and the download route share, and the live
limits a search request is held to."""

from __future__ import annotations

import re
from collections.abc import Sequence

from server.core.errors import LimitExceededError
from server.settings import settings

# The most hits a search request may name: the maximum of `search_top_k_max`, which bounds
# each call at run time, so every build accepts the same requests.
SEARCH_TOP_K_WIRE_MAX = 500  # not a setting: the wire bound of the search ops' top_k


def check_search_limits(
    *, top_k: int, sources: Sequence[str], kinds: Sequence[str], exclude: Sequence[str] = ()
) -> None:
    """Refuse a search request past the live settings that bound it: a `top_k` past
    `search_top_k_max`, more `sources` or `kinds` than `search_sources_max`, or more
    `exclude` refs than `search_exclude_max`, each refusal naming its setting."""
    if top_k > (cap := settings.search_top_k_max):
        raise LimitExceededError(field="top_k", setting="search_top_k_max", limit=cap, sent=top_k)
    cap = settings.search_sources_max
    for field, sent in (("sources", sources), ("kinds", kinds)):
        if len(sent) > cap:
            raise LimitExceededError(
                field=field, setting="search_sources_max", limit=cap, sent=len(sent)
            )
    if len(exclude) > (cap := settings.search_exclude_max):
        raise LimitExceededError(
            field="exclude", setting="search_exclude_max", limit=cap, sent=len(exclude)
        )


def text_download_filename(title: str, source_uri: str) -> str:
    """The file name a text-only document downloads under: a slug of the title, else of the
    last `source_uri` segment, with `.md`.

    ASCII letters, digits, `.`, `_` and `-` survive; every other run becomes
    one `-`. An existing `.md` suffix is kept rather than doubled; a title
    and URI that yield nothing fall back to `document.md`."""
    segment = source_uri.rstrip("/").rsplit("/", 1)[-1]
    for candidate in (title, segment):
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", candidate).strip("-._")[:80]
        if slug:
            return slug if slug.lower().endswith(".md") else f"{slug}.md"
    return "document.md"
