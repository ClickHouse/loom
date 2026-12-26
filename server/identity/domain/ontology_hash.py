"""The digest of a vocabulary term: `sha256` on each listed term, and what a register's
`if_match_sha256` is compared with.

The digest covers what the term says (its kind, name, stored status, text, relation fields,
parent type, derived rule, entity spec and code refs), never who changed it, when, or from which
source. Its form drops every field at its default, so a field a later build adds joins
the digest only on the terms that set it: two builds serving side by side digest an
unchanged term alike, and a client that read from one never meets a refusal from the
other.

Pure.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any, Final

# The digest of a scope that holds no row for the term.
ABSENT: Final = "absent"
# The fields a digest covers. Code refs enter as the ids the reader can read, sorted, beside
# the count of the others (`code_refs_hidden`), so no digest names a repository its reader
# cannot read.
HASHED: Final = frozenset(
    {
        "kind",
        "name",
        "status",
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
        "aliases",
        "parent_type",
        "entity",
        "derived",
        "code_refs",
        "code_refs_hidden",
    }
)
# The fields whose order says nothing: sorted before the digest.
SETS: Final = frozenset({"aliases", "from_types", "to_types", "code_refs"})


def row_fields(row: Mapping[str, Any], refs: Sequence[str], hidden: int = 0) -> dict[str, Any]:
    """A stored row's fields as its digest covers them, with `refs`, the id forms of its
    code refs a reader can read, beside the count of the others, `hidden`. The JSON
    columns are compared as values, so their key order says nothing."""
    return {
        "kind": row["kind"],
        "name": row["name"],
        "status": row.get("status") or "",
        "description": row.get("description") or "",
        "usage_notes": row.get("usage_notes") or "",
        "cardinality": row.get("cardinality") or "",
        "transitive": bool(row.get("transitive")),
        "inverse": row.get("inverse") or "",
        "direction": row.get("direction") or "",
        "authority_class": row.get("authority_class") or "",
        "from_types": list(row.get("from_types") or ()),
        "to_types": list(row.get("to_types") or ()),
        "attributes": _parsed(row.get("attributes")),
        "aliases": list(row.get("aliases") or ()),
        "parent_type": row.get("parent_type") or "",
        "entity": _parsed(row.get("entity_spec")),
        "derived": _parsed(row.get("derived_json")),
        "code_refs": list(refs),
        "code_refs_hidden": hidden,
    }


def _parsed(text: object) -> Any:
    """A stored JSON column's value; None for none, and text this build cannot parse as
    its text."""
    if not text:
        return None
    try:
        return json.loads(str(text))
    except ValueError:
        return str(text)


def form(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of `fields` a digest covers, each set sorted, and every one at its default
    ('', [], false, None, 0) left out."""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in HASHED or value in ("", None, False, 0) or value == []:
            continue
        out[key] = sorted(value) if key in SETS else value
    return out


def term_sha256(fields: Mapping[str, Any]) -> str:
    """The digest of a term's fields. A scope with no row for the term has no digest;
    callers send and compare `ABSENT` for it."""
    text = json.dumps(form(fields), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(text.encode()).hexdigest()
