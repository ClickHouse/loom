"""Only the unfiltered collection belongs in the cache."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_sources import _COMMIT, _catalog, _preview, _row, _select

_REPORT = "Our playlist groups tags of music entries during playback. "
_ASK = "Where is the complete list saved for reuse before a tag filter limits the result?"
_QUERY = _REPORT + _ASK
_OWNER = "src/library.py"
_SOURCE = """def read_music_entries(with_tags=False, tag_filter=()):
    tracks = state.tracks
    if tracks is None:
        tracks = source.pop("music") if "music" in source else []
        state.tracks = tracks
    if tag_filter:
        tracks = list(filter(lambda entry: entry[0] in tag_filter, tracks))
    if not with_tags:
        return [track[1] for track in tracks]
    return tracks"""
_FILES = {
    "src/playlist.py": "def list_playlists():\n    return get_music_entries()",
    _OWNER: _SOURCE,
}


def _check(files, query=_QUERY, expected=(), **first):
    catalog = _catalog(files, **first)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    reader = Mock(return_value=files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and deferred
    for client in eager, deferred:
        assert not client.shortlist(query, expected_commit="f" * 40)
        assert client.shortlist(query, expected_commit=_COMMIT) == expected
    if expected:
        assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
        reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "expression",
    [
        "list(filter(lambda entry: entry[0] in tag_filter, tracks))",
        "[entry for entry in tracks if entry[0] in tag_filter]",
    ],
)
def test_the_reused_value_is_filtered_only_for_the_returned_view(expression):
    source = _SOURCE.replace(
        "list(filter(lambda entry: entry[0] in tag_filter, tracks))", expression
    )
    _check({**_FILES, _OWNER: source}, expected=(_OWNER,))


async def test_a_report_cannot_make_a_preview_choose_the_consuming_module():
    page = _preview(tuple(_FILES), sources=_FILES)
    assert not await _select(page, _QUERY, _FILES)


@pytest.mark.parametrize(
    "query",
    [
        "Where are music entries cached before filtering by tag?",
        "The playlist displays music entries by tag. Where is the list kept before the tag filter runs?",
    ],
)
def test_the_request_can_name_the_collection_or_describe_its_use(query):
    source = _SOURCE.replace(
        'source.pop("music") if "music" in source else []', 'store.get("music", [])'
    )
    source = source[: source.index("    if not with_tags")] + "    return tracks"
    _check({**_FILES, _OWNER: source}, query, (_OWNER,))


def test_the_filter_can_name_a_plural_in_the_report():
    records = (
        _SOURCE.replace("read_music_entries", "get_tax_invoices")
        .replace("tag_filter", "city_filter")
        .replace("with_tags", "with_cities")
        .replace("tracks", "rows")
        .replace("music", "invoices")
    )
    files = {"src/dashboard.py": "def render_dashboard(): return display()", _OWNER: records}
    query = "The dashboard lists delivery cities of tax invoices. Where is the data stored before filtering by city?"
    _check(files, query, (_OWNER,))


@pytest.mark.parametrize(
    "old,new",
    [
        ("tracks = state.tracks", "tracks = state.other"),
        ("if tracks is None", "if other is None"),
        ("if tracks is None", "if tracks is not None"),
        ('"music" in source', '"music" in other'),
        ('"music" in source', '"extras" in source'),
        ("source.pop", "source.filter"),
        ('source.pop("music")', 'source.pop("music")[:1]'),
        ("source", "tracks"),
        ("tracks = source", "subset = source"),
        ("state.tracks = tracks", "other.tracks = tracks"),
        ("state.tracks = tracks", "state.tracks = subset"),
        ("state.tracks = tracks", "state.tracks = tracks\n        tracks = []"),
        ("if tag_filter", "if with_tags"),
        ("entry[0]", "another[0]"),
        ("entry[0]", "entry[1]"),
        ("in tag_filter", "not in tag_filter"),
        ("in tag_filter", "in other"),
        ("tag_filter, tracks", "tag_filter, other"),
        ("tracks = list(", "result = list("),
        ("return tracks", "return state.tracks"),
        ("for track in tracks", "for track in state.tracks"),
        ("with_tags=False", "filter=custom, with_tags=False"),
        ("with_tags=False", "list=custom, with_tags=False"),
        ("tag_filter=()", "tag_filter=(), *list"),
        ("tag_filter=()", "tag_filter=(), **filter"),
        ("tag_filter", "mood_filter"),
        ("tag_filter", "tag2_filter"),
        ("read_music_entries", "read_invoice_entries"),
        ("read_music_entries", "read_public_music_entries"),
    ],
)
def test_the_miss_filter_and_returns_must_use_the_same_collection(old, new):
    assert old in _SOURCE
    _check({**_FILES, _OWNER: _SOURCE.replace(old, new)})


@pytest.mark.parametrize("field", ["tracks", "list", "filter", "tag_filter"])
def test_ambiguous_sites_abstain_even_when_the_report_names_one_module(field):
    other = _SOURCE.replace("read_music_entries", "load_music_entries")
    files = {**_FILES, "src/other.py": other.replace("state.tracks", "state." + field)}
    _check(files)
    _check(dict(reversed(files.items())))


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("state.list = None", ()),
        ("state.filter = None", ()),
        ("labels = [filter.name for filter in filters]", ()),
        ("labels = {key: list for key, list in counts}", ()),
        ("key = lambda filter: filter.name", ()),
        ("types = (list for list in rows)", ()),
        ("list: type", ()),
        ("key = lambda arg=(filter := custom): arg", (_OWNER,)),
        ("labels = [(list := key) for key in keys]", (_OWNER,)),
        ("list = custom", (_OWNER,)),
        ("from custom import filter", (_OWNER,)),
    ],
)
def test_only_module_names_can_shadow_the_filter_builtins(prefix, expected):
    path = "src/other.py"
    other = _SOURCE.replace("read_music_entries", "load_music_entries").replace(
        "state.tracks", "state.list"
    )
    (row,) = _row(path, other)["declarations"]
    row["start_line"] += 1
    row["end_line"] += 1
    _check({path: prefix + "\n" + other, **_FILES}, expected=expected, declarations=[row])


@pytest.mark.parametrize("mismatch", ["span", "duplicate", "module"])
def test_the_index_must_identify_the_function_containing_the_filter(mismatch):
    catalog = _catalog(_FILES)
    name = "read_music_entries"
    (row,) = catalog._owners[name]
    rows = {
        "span": (replace(row, end=row.end - 1),),
        "duplicate": (row, row),
        "module": (replace(row, qualified="src.other::" + name),),
    }
    catalog = replace(catalog, _owners={**catalog._owners, name: rows[mismatch]})
    local = catalog.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and not local.shortlist(_QUERY, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("before", "after"),
        _QUERY.replace("complete", "partial"),
        _QUERY.replace("saved", "deleted"),
        _QUERY.replace("tag filter", "owner filter"),
        _QUERY.replace("music entries", "invoice entries"),
        _QUERY.replace("Our playlist", "Find the playlist"),
        _QUERY.replace("Our playlist", "Where is the playlist"),
        _QUERY.replace("Our playlist", "The PlaylistView"),
        _QUERY.replace("Our playlist", "The playlist tests"),
        _QUERY.replace("groups tags", "groups moods"),
        _QUERY.replace("limits", "restores"),
        _QUERY.replace("result?", "result and writes a log?"),
        _QUERY + " Where does playback start?",
    ],
)
def test_reversing_the_order_or_changing_the_subject_is_unsupported(query):
    _check(_FILES, query)


@pytest.mark.parametrize("opening", ["Inspect", "Open", "List", "Search for"])
def test_a_second_request_cannot_be_accepted_as_background(opening):
    _check(_FILES, _QUERY.replace("Our", opening + " the"))


@pytest.mark.parametrize(
    ("report", "other"),
    [
        (_REPORT, "playlist_groups"),
        ("The dashboard lists music entries by tag during playback. ", "during_playback"),
    ],
)
def test_the_direction_of_the_facet_identifies_the_collection(report, other):
    renamed = _SOURCE.replace("read_music_entries", "read_" + other)
    _check({**_FILES, _OWNER: renamed}, report + _ASK)
    _check({**_FILES, "src/also.py": renamed}, report + _ASK, (_OWNER,))


@pytest.mark.parametrize(
    "report",
    [
        "Two dashboard widgets read different tags of music entries. ",
        "Several clients fetch music entries by tag. ",
    ],
)
def test_a_counted_subject_can_describe_a_read(report):
    _check(_FILES, report + _ASK, (_OWNER,))


def test_a_counted_subject_cannot_hide_a_request():
    _check(_FILES, "Two users inspect tablets read tags of music entries. " + _ASK)


async def test_declarations_naming_only_the_list_and_tag_are_not_evidence_of_either_action():
    sources = {
        **_FILES,
        "src/playlist.py": "def list_playlist_tags():\n    return get_music_entries()",
    }
    _check(sources, expected=(_OWNER,))
    assert not await _select(_preview(tuple(sources), sources=sources), _QUERY, sources)


def test_the_membership_test_in_another_cache_can_span_lines():
    other = _SOURCE.replace("read_music_entries", "load_music_entries")
    other = other.replace(
        'source.pop("music") if "music" in source else []', 'store.get("music", [])'
    )
    other = other[: other.index("    if not with_tags")] + "    return tracks"
    other = other.replace("in tag_filter,", "in\n            tag_filter,")
    _check({**_FILES, "src/other.py": other})


@pytest.mark.parametrize(
    "text",
    [
        "Our playlist groups tags of music entry comments.",
        "Our playlist groups tags of music entries details during playback.",
        "Our playlist groups tags of music entries by tag.",
    ],
)
def test_the_head_of_the_collection_cannot_be_ignored(text):
    _check(_FILES, text + " " + _ASK)


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("Where is the music entries file cached before filtering by tag?", "read_music_entries"),
        ("Where are songs and albums cached before filtering by tag?", "read_song_albums"),
        ("Where are music entries cached before filtering by tag?", "read_music_file_entries"),
    ],
)
def test_erasing_a_word_cannot_make_two_different_collections_match(query, name):
    _check({**_FILES, _OWNER: _SOURCE.replace("read_music_entries", name)}, query)


@pytest.mark.parametrize(
    "parameter", ["*, tag_filter=()", "tag_filter=(), filter=None", "tag_filter=(), list=None"]
)
def test_a_competing_comprehension_can_take_keyword_only_parameters(parameter):
    other = _SOURCE.replace("read_music_entries", "load_music_entries")
    other = other.replace("tag_filter=()", parameter)
    other = other.replace(
        "list(filter(lambda entry: entry[0] in tag_filter, tracks))",
        "[entry for entry in tracks if entry[0] in tag_filter]",
    )
    _check({**_FILES, "src/other.py": other})


@pytest.mark.parametrize(
    ("collection", "facet", "function", "parameter", "expected"),
    [
        ("sales orders", "state", "sales_orders", "state", (_OWNER,)),
        ("sales orders", "state", "sales_orders", "stats", ()),
        ("state records", "tag", "state_records", "tag", (_OWNER,)),
        ("state records", "tag", "stats_records", "tag", ()),
        ("packing labels", "stage", "packing_labels", "stage", (_OWNER,)),
        ("packing labels", "stage", "packing_labels", "stages", ()),
        ("pack labels", "tag", "packed_labels", "tag", (_OWNER,)),
    ],
)
def test_distinct_identifiers_cannot_match_through_stemming(
    collection, facet, function, parameter, expected
):
    source = (
        _SOURCE.replace("music_entries", function)
        .replace("tag_filter", parameter + "_filter")
        .replace("state.", "cache.")
    )
    files = {"src/ui.py": "def render_page(): return None", _OWNER: source}
    query = f"The dashboard lists {collection} by {facet}. Where is the list kept before the {facet} filter runs?"
    _check(files, query, expected)
