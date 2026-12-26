"""The display and evidence fields of a verified citation, copied from the item of the read
it matched: title, link and dates, the source that wrote it and how far it is graded,
its lifecycle, where the passage sits, whether it is a discussion and its topic, its
tags and the start of its text, and for a statement its digest and the document sets it
read. A field the item lacks is '' or empty, never a guess. Pure: the read that completes
them is in the app layer (`server.assistant.app.citation_rows`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final, Literal, get_args

from server.core.evidence import clean_iso
from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import Kind, discussion_kind
from server.knowledge.domain.sources import json_object

# Which date a citation shows: '' when its item has neither.
DateKind = Literal["created", "modified", ""]
CITATION_TAGS_MAX: Final = 20  # not a setting: the wire's bound on a citation's tags
SNIPPET_CHARS: Final = 200  # not a setting: the wire's bound on a citation's snippet
_DISCUSSION_KINDS: Final = frozenset(get_args(Kind))
# The item fields that hold its text; the first one set gives the snippet.
_TEXT_KEYS = ("content", "text", "value", "body")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _time(value: object) -> str:
    return clean_iso(value) or ""


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _tags(value: object) -> list[str]:
    """The first CITATION_TAGS_MAX text items of a list; [] for anything else."""
    return _texts(value)[:CITATION_TAGS_MAX]


def _texts(value: object) -> list[str]:
    """The text items of a list; [] for anything else."""
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _discussion(value: object) -> str:
    """A discussion kind the wire knows; '' for anything else."""
    return value if isinstance(value, str) and value in _DISCUSSION_KINDS else ""


def _count(value: object) -> int:
    """A count of zero or more; 0 for anything else."""
    return value if type(value) is int and value >= 0 else 0


def display_fields(
    op: str, node: Mapping[str, Any], result: Mapping[str, Any], arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """The citation fields `node`, the item of `op`'s `result` a citation matched, carries:
    '' or empty for one it lacks. `arguments` are the call's own, naming the namespace a
    node names none of, and for a statement its document sets as the op applied them.
    Never raises on an odd shape."""
    synced = _mapping(node.get("synced_from"))
    discussion = _mapping(node.get("discussion"))
    lifecycle = _mapping(_mapping(node.get("use_guidance")).get("lifecycle"))
    locator = node.get("locator")
    snippet = next((v for k in _TEXT_KEYS if isinstance(v := node.get(k), str) and v), "")
    modified, created = _time(node.get("source_modified_at")), _time(node.get("created_at"))
    fields: dict[str, Any] = {
        "title": _text(node.get("title")),
        "link": source_fields.display_link(_text(node.get("source_link"))) or "",
        **_dates(modified, created),
        "synced_at": _time(synced.get("synced_at")),
        "status": _text(lifecycle.get("status")),
        "authority": _text(node.get("authority")),
        "complete": node.get("complete") is True or node.get("evidence") == "complete",
        "origin": dict(locator) if isinstance(locator, Mapping) else None,
        "namespace": _text(node.get("namespace")) or _text(arguments.get("namespace")),
        "source": _text(synced.get("name")),
        "source_kind": _text(synced.get("kind")),
        "discussion": _discussion(discussion.get("kind")),
        "topic": _text(discussion.get("topic")),
        "tags": _tags(node.get("tags")),
        "snippet": snippet[:SNIPPET_CHARS],
    }
    if op == "insights.query":
        fields["sql_digest"] = _text(result.get("sql_digest"))
        fields["doc_sets"] = _doc_sets(arguments.get("doc_sets"), result.get("doc_sets"))
    return fields


def _doc_sets(applied: object, reported: object) -> list[dict[str, Any]]:
    """Each document set a statement read, in the answer's order (by name): every filter
    of `applied`, the call's sets as the op applied them, beside what the answer reported
    the set held, paired by name. A set the answer did not report is left out."""
    specs = _mapping(applied)
    out: list[dict[str, Any]] = []
    for report in map(_mapping, reported if isinstance(reported, list) else ()):
        name = _text(report.get("name"))
        if name not in specs:
            continue
        spec = _mapping(specs[name])
        since, until = _time(spec.get("since")), _time(spec.get("until"))
        out.append(
            {
                "name": name,
                "predicate": _text(spec.get("contains")),
                "contains_whole": spec.get("contains_whole") is True,
                "query": _text(spec.get("query")),
                "match": "all" if spec.get("match") == "all" else "any",
                "tags": _texts(spec.get("tags")),
                "tags_every": spec.get("tags_every") is True,
                "prefix": _texts(spec.get("uri_prefix")),
                "sources": _texts(spec.get("sources")),
                "kinds": _texts(spec.get("kinds")),
                "window": (
                    {
                        "since": since,
                        "until": until,
                        "date": "created" if spec.get("date") == "created" else "modified",
                    }
                    if since or until
                    else None
                ),
                "documents": _count(report.get("documents")),
                "truncated": report.get("truncated") is True,
                "cut": _text(_mapping(report.get("cut")).get("reason")),
            }
        )
    return out


def row_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """The citation fields of a live document row: its title, its link and source date as
    a read serves them (`source_fields.served`), when its source created it, the date to
    show, whether it is a discussion, and its tags. A row carries no topic."""
    link, modified = source_fields.served(row.get("source_link"), row.get("source_modified_at"))
    metadata = json_object(_text(row.get("metadata")))
    return {
        "title": _text(row.get("title")),
        "link": link or "",
        **_dates(modified or "", _time(metadata.get(source_fields.CREATED_KEY))),
        "discussion": discussion_kind(metadata),
        "tags": _tags(row.get("tags")),
    }


def display_date(modified_at: str, created_at: str) -> tuple[str, DateKind]:
    """The date a citation shows and which one it is: the modified date, else the created
    one; ('', '') when the item has neither."""
    if modified_at:
        return modified_at, "modified"
    return (created_at, "created") if created_at else ("", "")


def _dates(modified_at: str, created_at: str) -> dict[str, str]:
    date, kind = display_date(modified_at, created_at)
    return {"date": date, "date_kind": kind, "modified_at": modified_at, "created_at": created_at}


__all__ = [
    "CITATION_TAGS_MAX",
    "SNIPPET_CHARS",
    "DateKind",
    "display_date",
    "display_fields",
    "row_fields",
]
