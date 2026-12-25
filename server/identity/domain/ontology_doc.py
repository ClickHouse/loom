"""The `loom-ontology/1` document: a namespace's vocabulary as one YAML or JSON tree, which
`namespace.export_ontology` writes (docs/features/ontology-files.md).

A document lists the terms the namespace sets, by kind and then name: its own terms whole,
and for each seed relation it stores a row of, a `follow: seed` entry with the fields the
namespace sets, a `copy_of: seed` entry with the relation fields it copies, or a
`hide: seed` entry. An entry leaves out every field at its default and holds what its
row's digest covers (`ontology_hash`), so its `stored_form` digests as the list's `sha256`.

YAML is written here, not by a library, so that a diff of two exports shows each changed
field on a line of its own: each term is a block mapping in `KEY_ORDER`, a list or a
mapping is in flow style when it fits in `FLOW_WIDTH` characters, text holding a line break
is a literal block when it reads back unchanged, and any other scalar is plain only when
both loaders (`yaml.SafeLoader` and libyaml's `yaml.CSafeLoader`) read it back as the same
string, else JSON-quoted. Comments carry what YAML cannot: the inherited fields at export
and the code refs left out.

Pure.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.errors import cut_text
from server.identity.domain import ontology_hash
from server.identity.domain.ontology_layers import term_of

FORMAT: Final = "loom-ontology/1"
# The keys of a term, in the order each entry writes them.
KEY_ORDER: Final = (
    "kind",
    "name",
    "status",
    "follow",
    "copy_of",
    "hide",
    "memory_facts",
    "parent_type",
    "aliases",
    "description",
    "usage_notes",
    "cardinality",
    "transitive",
    "inverse",
    "direction",
    "authority_class",
    "from_types",
    "to_types",
    "attributes",
    "derived",
    "entity",
    "code_refs",
    "meta",
)
# The most characters a list or a mapping takes in flow style; a longer one is a block,
# one item per line.
FLOW_WIDTH: Final = 60
# The most characters of a value an inherited-fields comment shows.
COMMENT_VALUE_CHARS: Final = 80

Layer = Literal["own", "follow", "copy_of", "hide"]
Status = Literal["accepted", "pending", "retired"]
Key = tuple[str, str]

_KINDS: Final = frozenset({"entity_type", "relation_verb", "attribute"})
# An own term's stored status, as a document writes it.
_OWN_STATUS: Final[Mapping[str, Status]] = {
    "accepted": "accepted",
    "pending": "pending",
    "tombstoned": "retired",
}
# A seed relation's stored status by (hidden, status, memory-facts use), the use None while
# the namespace follows the seed's default (`ontology_layers`).
_SEED_ROW: Final[Mapping[tuple[bool, Status, bool | None], str]] = {
    (False, "accepted", None): "follows",
    (False, "accepted", True): "accepted",
    (False, "accepted", False): "unused",
    (False, "pending", None): "pending",
    (True, "accepted", None): "tombstoned_follows",
    (True, "accepted", True): "tombstoned",
    (True, "accepted", False): "tombstoned_unused",
    (True, "pending", None): "tombstoned_pending",
}
_SEED_STATE: Final = {stored: state for state, stored in _SEED_ROW.items()}
# The digest's fields an entry holds as its own keys, not in `fields`.
_KEYED: Final = frozenset({"kind", "name", "status", "code_refs_hidden"})


@dataclass(frozen=True, slots=True)
class TermEntry:
    """One term of a document."""

    kind: str
    name: str
    # The namespace's own term, or its follow, copy or hide of a term it inherits.
    layer: Layer
    layer_of: Literal["", "seed"]
    status: Status
    # Whether memory facts use a seed relation, set in the namespace; None follows the
    # seed's default.
    memory_facts: bool | None
    # Every other field the term sets, as its digest covers them (`ontology_hash.form`):
    # sets sorted, code refs in id form, only those the reader can read.
    fields: Mapping[str, Any]
    # Code refs in repositories the reader cannot read: counted, never named.
    code_refs_hidden: int = 0

    def stored_status(self) -> str:
        """The status the term's row stores."""
        if self.layer == "own":
            return "tombstoned" if self.status == "retired" else self.status
        return _SEED_ROW[(self.layer == "hide", self.status, self.memory_facts)]

    def canonical(self) -> dict[str, Any]:
        """The term as its digest covers it, with the code refs the reader can read alone:
        two entries of one term compare by it."""
        stated = {"kind": self.kind, "name": self.name, "status": self.stored_status()}
        return ontology_hash.form({**stated, **self.fields})

    def stored_form(self) -> dict[str, Any]:
        """`canonical` with the count of hidden code refs: the fields the term's listed
        `sha256` digests (`ontology_hash.term_sha256`)."""
        return ontology_hash.form({**self.canonical(), "code_refs_hidden": self.code_refs_hidden})


@dataclass(frozen=True, slots=True)
class Document:
    # (org, namespace) the document was exported from
    scope: tuple[str, str]
    terms: Mapping[Key, TermEntry]


def entry_of(row: Mapping[str, Any], readable: Sequence[str]) -> TermEntry | None:
    """The entry of a stored row as a reader sees it, `readable` the id forms of its code
    refs that reader can read; None for a row this build cannot read: a kind or a status it
    does not know, or a relation whose fields it cannot parse."""
    kind, name, status = str(row["kind"]), str(row["name"]), str(row["status"])
    if kind not in _KINDS:
        return None
    term = term_of(row)
    if kind == "relation_verb" and term.relation is None:
        return None
    hidden = len(row.get("code_refs") or ()) - len(readable)
    digested = ontology_hash.form(ontology_hash.row_fields(row, readable))
    fields = {k: v for k, v in digested.items() if k not in _KEYED}
    if term.origin == "namespace":
        if status not in _OWN_STATUS:
            return None
        return TermEntry(kind, name, "own", "", _OWN_STATUS[status], None, fields, hidden)
    if status not in _SEED_STATE:
        return None
    hide, live, memory_facts = _SEED_STATE[status]
    layer: Layer = "hide" if hide else "copy_of" if term.copy_of else "follow"
    return TermEntry(kind, name, layer, "seed", live, memory_facts, fields, hidden)


def inherited_comment(source: str, fields: Mapping[str, Any]) -> str:
    """The comment above a `follow` or `copy_of` entry: the inherited term's shared
    `fields` as they are at export, from `source` ("seed"), each value cut at
    `COMMENT_VALUE_CHARS` characters and its line breaks escaped."""
    said = "; ".join(_said(key, fields[key]) for key in KEY_ORDER if key in fields)
    return f"{source} at export: {said}"


def hidden_refs_comment(n: int) -> str:
    """The comment above an entry whose `n` code refs the reader cannot read."""
    if n == 1:
        return "1 code ref in a repository you cannot read; an apply keeps it"
    return f"{n} code refs in repositories you cannot read; an apply keeps them"


def tree(
    doc: Document, *, refs: Mapping[str, str], meta: Mapping[Key, Mapping[str, Any]] | None
) -> dict[str, Any]:
    """The document as one tree of mappings, lists and scalars: what `render_yaml` and
    `render_json` write, and a loader reads back. `refs` maps each readable code ref's id
    form to its display form; `meta`, when given, holds each term's `meta` mapping."""
    org, namespace = doc.scope
    return {
        "format": FORMAT,
        "scope": {"org": org, "namespace": namespace},
        "terms": [
            _term(doc.terms[key], refs, None if meta is None else meta[key])
            for key in sorted(doc.terms)
        ],
    }


def _term(
    entry: TermEntry, refs: Mapping[str, str], meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    values: dict[str, Any] = {"kind": entry.kind, "name": entry.name, **entry.fields}
    if entry.status != "accepted":
        values["status"] = entry.status
    if entry.layer != "own":
        values[entry.layer] = entry.layer_of
    if entry.memory_facts is not None:
        values["memory_facts"] = entry.memory_facts
    if "code_refs" in values:
        values["code_refs"] = sorted(refs[ref] for ref in values["code_refs"])
    if meta is not None:
        values["meta"] = dict(meta)
    return {key: values[key] for key in KEY_ORDER if key in values}


def render_json(
    doc: Document,
    *,
    refs: Mapping[str, str],
    meta: Mapping[Key, Mapping[str, Any]] | None = None,
) -> str:
    """The document as JSON: the tree of `tree`, indented, with no comment."""
    return json.dumps(tree(doc, refs=refs, meta=meta), ensure_ascii=False, indent=2) + "\n"


def render_yaml(
    doc: Document,
    *,
    refs: Mapping[str, str],
    comments: Mapping[Key, str],
    meta: Mapping[Key, Mapping[str, Any]] | None = None,
) -> str:
    """The document as YAML: the tree of `tree`, each term a block mapping, with
    `comments` (one line each, by term) above their entries, then the count of the code
    refs left out."""
    data = tree(doc, refs=refs, meta=meta)
    out: list[str] = []
    _node("format:", data["format"], 0, out)
    _node("scope:", data["scope"], 0, out)
    out.append("terms:" if data["terms"] else "terms: []")
    for key, term in zip(sorted(doc.terms), data["terms"], strict=True):
        out += [f"  # {line}" for line in _comment_lines(doc.terms[key], comments.get(key))]
        first = len(out)
        _block(term, 4, out)
        out[first] = "  - " + out[first][4:]
    return "\n".join(out) + "\n"


def _comment_lines(entry: TermEntry, inherited: str | None) -> Iterator[str]:
    if inherited:
        yield inherited
    if entry.code_refs_hidden:
        yield hidden_refs_comment(entry.code_refs_hidden)


# ─── The YAML writer ──────────────────────────────────────────────────────────

# A scalar both loaders read back as this string when plain: a letter or `_` first, so
# no number, date or indicator, then these characters alone.
_PLAIN: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_ .,/:#@()'-]*")
# Words YAML 1.1 reads as a boolean or null, in any case.
_RESOLVED: Final = frozenset({"y", "yes", "n", "no", "true", "false", "on", "off", "null"})
# Characters YAML does not take raw in a quoted scalar, or reads as a line break there:
# written as `\uXXXX`. JSON quoting escapes the other control characters.
_RAW_REFUSED: Final = re.compile("[\x7f-\x9f\u2028\u2029\ufffe\uffff]")
# The fields an inherited-fields comment quotes, as text.
_TEXT_FIELDS: Final = frozenset({"description", "usage_notes"})


def _plain(text: str, *, flow: bool) -> bool:
    """Whether `text` reads back as itself written plain: in flow style it also holds no
    `,`, which ends an item there (the pattern admits no `[]{}`)."""
    return (
        _PLAIN.fullmatch(text) is not None
        and text.lower() not in _RESOLVED
        and ": " not in text
        and " #" not in text
        and not text.endswith((":", " "))
        and not (flow and "," in text)
    )


def _quoted(text: str) -> str:
    """`text` JSON-quoted, which YAML reads as a double-quoted scalar, with the characters
    YAML refuses raw escaped. Text outside the BMP stays literal: YAML does not join
    surrogate escapes."""
    quoted = json.dumps(text, ensure_ascii=False)
    return _RAW_REFUSED.sub(lambda m: f"\\u{ord(m.group()):04x}", quoted)


def _number(value: float) -> str:
    """A float YAML 1.1 reads back as one: its float pattern needs a `.` before an
    exponent."""
    if math.isnan(value):
        return ".nan"
    if math.isinf(value):
        return ".inf" if value > 0 else "-.inf"
    mantissa, e, exponent = repr(value).partition("e")
    if "." not in mantissa:
        mantissa += ".0"
    return mantissa + e + exponent


def _scalar(value: Any, *, flow: bool) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _number(value)
    text = str(value)
    return text if _plain(text, flow=flow) else _quoted(text)


def _literal(text: str) -> bool:
    """Whether `text` holding a line break reads back unchanged as a `|-` block: its first
    character sets the block's indentation, so it is no space or line break; `|-` drops a
    final line break; and every line is printable with no trailing whitespace."""
    return (
        "\n" in text
        and text[0] not in " \n"
        and not text.endswith("\n")
        and all(line.isprintable() and line == line.rstrip() for line in text.split("\n"))
    )


def _flow(value: Mapping[str, Any] | list[Any]) -> str:
    if isinstance(value, Mapping):
        items = (f"{_scalar(k, flow=True)}: {_flow_item(v)}" for k, v in value.items())
        return "{" + ", ".join(items) + "}"
    return "[" + ", ".join(_flow_item(v) for v in value) + "]"


def _flow_item(value: Any) -> str:
    return _flow(value) if isinstance(value, Mapping | list) else _scalar(value, flow=True)


def _node(head: str, value: Any, indent: int, out: list[str]) -> None:
    """Append `value` after `head` (`key:` or `-`) at `indent` spaces: a scalar or a short
    flow collection on the head's line, a literal block or a block collection under it."""
    pad = " " * indent
    if isinstance(value, Mapping | list):
        flow = _flow(value)
        if len(flow) <= FLOW_WIDTH:
            out.append(f"{pad}{head} {flow}")
        else:
            out.append(f"{pad}{head}")
            _block(value, indent + 2, out)
    elif isinstance(value, str) and _literal(value):
        out.append(f"{pad}{head} |-")
        out += [f"{pad}  {line}" if line else "" for line in value.split("\n")]
    else:
        out.append(f"{pad}{head} {_scalar(value, flow=False)}")


def _block(value: Mapping[str, Any] | list[Any], indent: int, out: list[str]) -> None:
    """Append a block collection whose items start at `indent` spaces. A sequence item that
    is itself a block starts on its `-` line."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            _node(f"{_scalar(key, flow=False)}:", item, indent, out)
        return
    for item in value:
        if isinstance(item, Mapping | list) and len(_flow(item)) > FLOW_WIDTH:
            first = len(out)
            _block(item, indent + 2, out)
            out[first] = " " * indent + "- " + out[first][indent + 2 :]
        else:
            _node("-", item, indent, out)


def _said(key: str, value: Any) -> str:
    """One field of an inherited-fields comment: its name, then its value on one line."""
    label = key.replace("_", " ")
    if value is True:
        return label
    if isinstance(value, list):
        text = ", ".join(str(v["name"]) if isinstance(v, Mapping) else str(v) for v in value)
    else:
        text = str(value)
    text = cut_text(text, COMMENT_VALUE_CHARS)
    shown = _quoted(text) if key in _TEXT_FIELDS or not _plain(text, flow=False) else text
    return f"{label} {shown}"
