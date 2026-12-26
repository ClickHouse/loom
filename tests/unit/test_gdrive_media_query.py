"""A Drive source's `audio` and `video` kinds: stored after the document kinds, listed by
media-type prefix in the store's query, and streamed only from the store's file host."""

from __future__ import annotations

import pytest

from server.clients import gdrive
from server.core.errors import BadConfigError
from server.knowledge.domain import sources


def test_media_kinds_are_stored_after_the_document_kinds() -> None:
    assert sources.parse_include(["video", "pdf", "audio"]) == ["pdf", "audio", "video"]
    with pytest.raises(BadConfigError, match="audio, video"):
        sources.parse_include(["mp3"])


def test_a_filter_takes_media_kinds() -> None:
    item = sources._filter_item({"type": "filter", "kinds": ["video", "docs"]}, "items[0]")
    assert item["kinds"] == ["docs", "video"]


def test_a_media_kind_names_a_prefix_not_a_type() -> None:
    include = ["docs", "audio", "video"]
    assert sources.include_mime_types(include) == [sources.GDRIVE_MIME_TYPES["docs"]]
    assert sources.include_media_prefixes(include) == ["audio/", "video/"]
    assert sources.include_media_prefixes(include, ["video"]) == ["video/"]
    assert sources.include_mime_types(include, ["video"]) == []


def test_a_store_type_falls_under_its_media_kind() -> None:
    assert sources.media_kind_of("audio/mpeg") == "audio"
    assert sources.media_kind_of("video/quicktime") == "video"
    assert sources.media_kind_of("application/pdf") == ""
    assert "name its kind in include" in sources.unread_file_note("audio/mp4")


def test_the_query_matches_each_prefix_quoted() -> None:
    docs = sources.GDRIVE_MIME_TYPES["docs"]
    assert gdrive.drive_query([docs], ["audio/"]) == (
        f"trashed = false and (mimeType = '{docs}' or mimeType contains 'audio/')"
    )
    assert gdrive.folder_query(["f1"], [], ["video/"]) == (
        "('f1' in parents) and trashed = false and (mimeType contains 'video/')"
    )
    query = gdrive.filter_query({"name_contains": "call"}, [], ["audio/"])
    assert query.startswith("trashed = false and (mimeType contains 'audio/')")
    # Without a prefix the clause is the exact types alone.
    assert gdrive.drive_query([docs]) == f"trashed = false and (mimeType = '{docs}')"


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://www.googleapis.com/drive/v3/files/x?alt=media", True),
        ("http://www.googleapis.com/drive/v3/files/x", False),
        ("https://elsewhere.example.com/x", False),
        ("https://www.googleapis.com.example.com/x", False),
    ],
)
def test_a_download_goes_only_to_the_stores_file_host(url: str, allowed: bool) -> None:
    assert gdrive._store_host(url) is allowed
