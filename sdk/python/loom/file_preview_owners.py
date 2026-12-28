"""Check explicitly requested classes against live method previews."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom.file_intent import ClassRole, class_role, class_roles, sentences
from loom.file_scoped_pairs import (
    OTHER_CLASS_TARGET,
    directories_agree,
    indexed_class,
    indexed_method,
    unscoped_report,
)
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
    _python_body,
    _python_method_owner,
    _python_names,
    _python_stub,
)

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_scoped_pairs import Method

_Terms = Callable[[str], Iterator[bytes]]
_Leads = Callable[[str, str], bool]


class _Member(NamedTuple):
    method: _Declaration
    action: str
    details: frozenset[bytes]
    direct: bool
    exact: bool

    def supported(self, methods: tuple[Method, ...], leads: _Leads | None) -> bool:
        if self.exact:
            return True
        if not leads:
            return False
        for site in methods:
            if site.declaration is not self.method:
                continue
            # An explicit action needs all its objects. For a description,
            # require independent evidence in the method name and body.
            if self.direct:
                if not self.details <= site.identifiers:
                    return False
            elif self.details.isdisjoint(site.identifiers):
                return False
            return leads(self.method.path, self.action)
        return False


class Members(NamedTuple):
    matches: tuple[_Member, ...]

    def paths(
        self, methods: tuple[Method, ...] = (), leads: _Leads | None = None
    ) -> tuple[str, ...]:
        if not all(m.supported(methods, leads) for m in self.matches):
            return ()
        return tuple(m.method.path for m in self.matches)


def _match(
    catalog: FileCatalog, rows: Mapping[str, Mapping[str, Any]], role: ClassRole, terms: _Terms
) -> _Member | None:
    name, action = role
    if OTHER_CLASS_TARGET.search(action) or _ordered_anchors(action):
        return None
    if any(word in catalog._owners for word in re.findall(r"\b[A-Z]\w*\b", action)):
        return None
    cls = indexed_class(catalog, name)
    if not cls or not (row := rows.get(cls.path)) or row.get("via") != "both":
        return None
    names = _python_names(row)
    if not names or names[0] != name or row.get("kind") not in ("function", "method"):
        return None
    method = indexed_method(cls, names[1], catalog._owners.get(names[1], ()))
    if (
        not method
        or method.qualified != row["symbol"]
        or method.start != row["start_line"]
        or method.end != row["end_line"]
    ):
        return None
    numbered = row["body"].removesuffix("\n").split("\n")
    lines = [line.partition("\t")[2] for line in numbered]
    if numbered[0].partition("\t")[0] != str(method.start) or lines[0].lstrip().startswith("@"):
        return None
    complete = len(lines) == method.end - method.start + 1
    body = _python_body(lines)
    if body is None:
        if complete:
            return None
    elif _python_stub(body, complete=complete):
        return None
    # Use the full action vocabulary. Dropping "get" from get_stored_receipt
    # would turn a read into an exact match for "store the receipt".
    ordered = tuple(terms(re.sub(r"\b(?:an?|the) ", "", action)))
    label = tuple(terms(method.name))
    words = frozenset(ordered)
    if len(words) < 2 or words.isdisjoint(label):
        return None
    details = words.difference(label)
    exact = complete and ordered == label
    direct = ordered[0] == label[0]
    if not exact:
        if (not details and ordered != label) or (
            not direct and (len(label) < 2 or ordered[0] in label)
        ):
            return None
        # Only methods with a branch enter the local syntax index.
        if complete and not any(
            isinstance(node, ast.If)
            for statement in body or ()
            if not isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(statement)
        ):
            return None
    return _Member(method, action, details, direct, exact)


def method_roles(query: str, preview: Mapping[str, Any]) -> tuple[ClassRole, ...] | None:
    """A file-level match cannot override a conflict in a requested method."""
    roles: tuple[ClassRole, ...] | None = class_roles(query)
    if not roles:
        parts = sentences(query)
        if (
            len(parts) != 2
            or parts[0].asked
            or len(_ordered_anchors(query)) < 2
            or not unscoped_report(parts[0].text)
            or not (role := class_role(parts[1].action))
            or _ordered_anchors(role.action)
        ):
            return None
        roles = (role,)
    owners = {_python_method_owner(row) for row in preview["results"]}
    return roles if all(role.name in owners for role in roles) else None


def requested_members(
    catalog: FileCatalog,
    query: str,
    roles: tuple[ClassRole, ...],
    files: Mapping[str, str],
    preview: Mapping[str, Any],
    terms: _Terms,
) -> Members | None:
    if _OTHER_INTENT.search(query) or _OTHER_OWNER.search(query) or _EXCLUSION.search(query):
        return None
    if files.keys() - {m.path for m in catalog._modules}:
        return None
    rows = {r["path"]: r for r in preview["results"] if r["path"] in files}
    matches = []
    for role in roles:
        member = _match(catalog, rows, role, terms)
        if not member or (
            len(roles) == 1
            and (
                not member.exact
                or not directories_agree(catalog, sentences(query)[0].text, member.method.path)
            )
        ):
            return None
        matches.append(member)
    matches.sort(key=lambda m: tuple(files).index(m.method.path))
    if not _locations(query, tuple(m.method.path for m in matches)):
        return None
    return Members(tuple(matches))
