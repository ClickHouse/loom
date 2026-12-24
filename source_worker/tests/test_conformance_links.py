"""The `relations` and `facets` criteria on variants of their `meets` recordings, each
fetch answer edited the way a reader goes wrong: a link or value it should not state, a
relation the spec does not declare, a target no recorded document or https link names,
a malformed field or value, and nothing stated at all."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import PAIRS, outcome, qualified, subject

Edit = Callable[[dict[str, Any]], None]


def _edited(tmp_path: Path, word: str, answer: str, edit: Edit) -> Path:
    """A copy of the word's `meets` recording whose fetch answer `answer` (a path under
    the recording) is changed by `edit`, given the answer's structured content."""
    copied = tmp_path / "fixtures"
    shutil.copytree(PAIRS / word / "meets" / "fixtures", copied)
    recorded_file = copied / answer
    recorded = json.loads(recorded_file.read_text())
    edit(recorded["result"]["structuredContent"])
    recorded_file.write_text(json.dumps(recorded))
    return copied


def _set_links(links: list[dict[str, str]]) -> Edit:
    def edit(document: dict[str, Any]) -> None:
        document["links"] = links

    return edit


def _set_facets(facets: list[dict[str, str]]) -> Edit:
    def edit(document: dict[str, Any]) -> None:
        document["facets"] = facets

    return edit


_STATED = [
    {"relation": "references", "to": "doc-0002"},
    {"relation": "references", "to": "https://docs.example.com/guides/deploy"},
]


@pytest.mark.parametrize(
    ("links", "reason"),
    [
        ([*_STATED, {"relation": "references", "to": "doc-0003"}], "link_extra"),
        ([_STATED[0], {"relation": "cites", "to": _STATED[1]["to"]}], "link_relation"),
        ([_STATED[0], {"relation": "References", "to": _STATED[1]["to"]}], "link_relation"),
        ([_STATED[0], {"relation": "references", "to": "doc-0099"}], "link_target"),
        (
            [_STATED[0], {"relation": "references", "to": "http://docs.example.com/a"}],
            "link_target",
        ),
        ([_STATED[0]], "link_missing"),
        ([], "link_missing"),
    ],
)
async def test_a_stated_link_that_differs_from_the_recorded_ones_fails_relations(
    tmp_path: Path, links: list[dict[str, str]], reason: str
) -> None:
    copied = _edited(tmp_path, "relations", "e0/fetch-1.json", _set_links(links))
    result = await qualified(subject(PAIRS / "relations" / "meets", fixtures=copied))
    assert outcome(result, "relations") == ("failed", reason)


_GIVEN = [{"field": "status", "value": "open"}, {"field": "team", "value": "platform"}]


@pytest.mark.parametrize(
    ("facets", "reason"),
    [
        ([*_GIVEN, {"field": "team", "value": "infra"}], "facet_extra"),
        ([*_GIVEN, {"field": "owner", "value": "acme"}], "facet_extra"),
        ([_GIVEN[0], {"field": "Team", "value": "platform"}], "facet_value"),
        ([_GIVEN[0], {"field": "team", "value": "plat\u0007form"}], "facet_value"),
        ([_GIVEN[0], {"field": "team", "value": "p" * 257}], "facet_value"),
        ([_GIVEN[0]], "facet_missing"),
        ([], "facet_missing"),
    ],
)
async def test_a_value_that_differs_from_the_recorded_ones_fails_facets(
    tmp_path: Path, facets: list[dict[str, str]], reason: str
) -> None:
    copied = _edited(tmp_path, "facets", "e0/fetch-1.json", _set_facets(facets))
    result = await qualified(subject(PAIRS / "facets" / "meets", fixtures=copied))
    assert outcome(result, "facets") == ("failed", reason)


async def test_a_recording_that_states_no_link_or_facet_proves_neither(tmp_path: Path) -> None:
    pair = PAIRS / "relations" / "meets"
    for word in ("relations", "facets"):
        copied = tmp_path / word
        shutil.copytree(PAIRS / word / "meets" / "fixtures", copied)
        manifest_file = copied / "manifest.json"
        manifest = json.loads(manifest_file.read_text())
        manifest["expect"].pop("links", None)
        manifest["expect"].pop("facets", None)
        manifest_file.write_text(json.dumps(manifest))
        result = await qualified(subject(pair, fixtures=copied, words=[word]))
        assert outcome(result, word) == ("failed", "no_fixtures")
