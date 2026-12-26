"""A typed record's hit names the class its record stores, on `memory.search` and on the
hits `memory.ask` answers from.

A record whose write declared `imported` is read by that class, so a transport that fences
copied text fences its excerpt; a record whose write declared none is `asserted`, Loom's
own. The record leg selects the class with the record, so neither read gives a hit a class
of its own. Both reads ask for the temporal mode, whose plan always holds the record leg.
Needs LOOM_BASE_URL.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_calls import ok, post
from tests.integration._resources import unique_org

_NS = "record-class"
_AGENT = "desk-bot"
_SCHEMA = {
    "name": "vendor_desk",
    "fields": [
        {"name": "vendor", "type": "string", "required": True},
        {"name": "extension", "type": "string"},
    ],
    "created_by": "record-hit-class-test",
}
# By record key: the class its write declares (None: none) and the class its hit names.
_RECORDS: dict[str, tuple[str | None, str]] = {
    "desk/harbour": ("imported", "imported"),
    "desk/orchard": (None, "asserted"),
}
_NAMED = {key: named for key, (_, named) in _RECORDS.items()}
# By record key: its vendor and its extension. The two records share few words beyond the
# query's, since a search serves one hit for records whose text is nearly the same.
_TEXT: dict[str, tuple[str, str]] = {
    "desk/harbour": ("the harbour vendor desk beside the ferry quay", "phone extension 4417"),
    "desk/orchard": (
        "orchard fruit vendor desk on the north road",
        "phone extension 9026 after noon",
    ),
}
# Every word of it stands in each record, so the record leg ranks both.
_QUERY = "vendor desk phone extension"
_READS = {
    "memory.search": {"top_k": 10},
    # The hits alone: no model is called.
    "memory.ask": {"allow_synthesis": False},
}


def _record_classes(answer: dict[str, Any]) -> dict[str, str]:
    """The class each record hit of a search or ask answer names, by the hit's key."""
    return {
        str(h["memory_key"]): str(h["source_class"])
        for h in answer["results"]
        if h.get("source") == "record"
    }


@pytest.fixture
def written(control_plane_url: str, mint_test_token: Callable[..., str]) -> tuple[str, str]:
    """An org whose namespace holds one record per entry of `_RECORDS`, and a token that
    wrote them."""
    org = unique_org("record-class")
    token = mint_test_token(org=org, namespaces=[_NS], roles=["writer", "admin"])
    at = {"org": org, "namespace": _NS}
    ok(post(control_plane_url, token, "memory_schema.register", {**at, **_SCHEMA}))
    for key, (declared, _) in _RECORDS.items():
        body: dict[str, Any] = {
            **at,
            "agent": _AGENT,
            "schema_name": _SCHEMA["name"],
            "memory_key": key,
            "fields": {
                "vendor": {"value": _TEXT[key][0]},
                "extension": {"value": _TEXT[key][1]},
            },
        }
        if declared is not None:
            body["source_class"] = declared
        ok(post(control_plane_url, token, "memory.record.write", body))
    return org, token


@pytest.mark.parametrize("op", sorted(_READS))
def test_a_record_hit_names_the_class_its_record_stores(
    written: tuple[str, str], control_plane_url: str, op: str
) -> None:
    """Fails when a record hit names a class other than its record's: `imported` for the
    record whose write declared it, `asserted` for the one written with none. Fails too
    when a read serves no hit for one of the records."""
    org, token = written
    body = {
        "org": org,
        "namespace": _NS,
        "agent": _AGENT,
        "query": _QUERY,
        "search_mode": "temporal",
        **_READS[op],
    }

    def served() -> dict[str, str] | None:
        named = _record_classes(ok(post(control_plane_url, token, op, body)))
        return named if set(named) >= set(_NAMED) else None

    # A record reaches the leg's table a moment after its write under some stores.
    named = wait_until(served, description=f"{op} to serve a hit for each record")
    assert named == _NAMED
