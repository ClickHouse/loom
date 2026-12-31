"""An in-memory directory of declaration owners at one indexed commit."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from loom import (
    file_class_handlers,
    file_class_operands,
    file_composition,
    file_dispatch,
    file_encoders,
    file_factory_defaults,
    file_field_writes,
    file_path_builders,
    file_query_values,
)
from loom.file_annotations import names_annotation
from loom.file_behaviors import _available
from loom.file_callback_recovery import needs_recovery
from loom.file_class_questions import request as class_question
from loom.file_conflicts import diagnostic_names
from loom.file_endpoints import contextual_names
from loom.file_headers import response_header
from loom.file_intent import (
    _COMMAND,
    Sentence,
    class_role,
    class_roles,
    inline_names,
    sentences,
    simple_report,
)
from loom.file_intervals import names_boundary
from loom.file_java_conditions import needs_condition
from loom.file_links import Link, connected, read_links
from loom.file_ordering import OrderSite, read_orders, reports_tie
from loom.file_ownership import needs_copy
from loom.file_reported_owner import request as reported_owner
from loom.file_scoped_pairs import _MORE_ACTIONS, indexed_method, restricted_location
from loom.file_scopes import LocalFunction, read_scopes
from loom.file_selection import (
    _DEFINITION_REQUEST,
    _OTHER_OWNER,
    _QUESTION_START,
    _complete,
    _is_package_reference,
    _locations,
    _missing_action,
    _ordered_anchors,
    class_request,
    definition_reference,
    join_locations,
    looks_named,
    repository_path,
    source_command,
)
from loom.file_slices import split_matcher
from loom.file_sources import (
    DeferredSources,
    SourceCatalog,
    can_use_sources,
    source_catalog,
    source_paths,
)
from loom.file_string_parts import string_request
from loom.file_topics import Topic, match, topic
from loom.pointers import implementation_path

_FILES = 500
_ROWS = 8192
_SHA = re.compile("(?!0{40})[0-9a-f]{40}")
_REQUEST = re.compile(rf"\b(?:{_QUESTION_START.pattern}|{_COMMAND.pattern})", re.I)
_DEFINITION_INTENT = re.compile(
    rf"\b{_DEFINITION_REQUEST.format(name=r'.+?')}"
    r"|\b(?:which|what)\b.*?\b(?:defines|declares|implements)\b"
    r"|\b(?:definition|declaration|implementation)\s+of\b",
    re.I,
)
_WHERE_IMPLEMENTED = re.compile(r"\bwhere\s+(?:is|are)\s+.+?\s+implemented\b", re.I)


def _class_observation(text: str, name: str) -> bool:
    # A contrast describes two observations. A noun phrase such as
    # "the reports page" or a relative clause can request a second class.
    report = text.replace(", but ", " but ")
    report = re.sub(r"^(?:Two|Several|Some) ", "The ", report)
    # In a location phrase, list is a noun. Keep the original words
    # for the two observation checks below.
    statement = re.sub(r"\b(in|on) (a|the) list(?= but |$)", r"\1 \2 collection", report)
    # A method in a report about transferring bytes can name an
    # HTTP verb. Keep other uses of HEAD as a checkout constraint.
    statement = re.sub(
        r"\b(sends?|receives?|returns?) (bytes|data) (?:even )?for HEAD\b",
        r"\1 \2",
        statement,
    )
    if not simple_report(statement) or re.search(
        r"\b(?:that|which|whose|who|then|and|or|not|never|so|yet|thus|hence|therefore|"
        r"while|since|because|essential|your|you|reply|snippets?|response|head)\b",
        statement,
        re.I,
    ):
        return False
    contrast = report.split(" but ")
    context = re.escape(name)
    if len(contrast) == 2:
        # The other class must be the subject of the observation
        # or identify the test that exposed it.
        if not (
            re.match(rf"(?:My|Our|The|An?) {context} ", contrast[0])
            or re.search(rf" in (?:my|our|the) {context} test$", contrast[1])
        ):
            return False
        subject = r"(?:[Tt]he|[Aa]n?|[Mm]y|[Oo]ur) [a-zA-Z]+(?: [a-zA-Z]+)? "
        observed = (
            r"(?:shows?|sends?|sees?|returns?|displays?|prints?|"
            r"receives?|contains?|produces?|raises?) "
        )
        # Limit the observation to a noun phrase and an optional modifier.
        word = r"(?!(?:on|over|for|in|at|from|under|using|against)\b)[a-z]+"
        phrase = rf"{word}(?: {word}){{0,2}}"
        modifier = (
            rf"(?: (?:on|in) (?:an?|the) (?:{word} )?"
            r"(?:connection|link|network|path|list|table|line|row|screen|page|display)|"
            r" (?:over|for) [A-Z]+)?"
        )
        observation = subject + observed + phrase + modifier
        if not re.fullmatch(observation, contrast[0]):
            return False
        return bool(
            re.fullmatch(observation, contrast[1])
            or re.fullmatch(
                subject + r"(?:is|are|was|were) [a-z]+(?: in (?:my|our|the) [A-Za-z]+ test)?",
                contrast[1],
            )
        )
    return len(contrast) == 1 and bool(
        re.fullmatch(
            rf"The [a-z]+(?: [a-z]+)? in (?:an?|the) [a-z]+ of {context} [a-z]+ "
            r"(?:differs?|disagrees?) (?:only )?(?:in|about) [a-z]+",
            report,
        )
    )


def _equality_method(catalog: FileCatalog, owner: _Declaration) -> bool:
    """A type being checked can also be an argument at a different use site."""
    if owner.path.endswith(".py"):
        method = "__eq__"
    elif owner.path.endswith(".java"):
        method = "equals"
    else:
        return False
    candidate = indexed_method(owner, method, catalog._owners.get(method, ()))
    if not candidate:
        return False
    # A declaration in an anonymous class can share the outer class
    # name in the listing. A second enclosing scope rules it out.
    return not any(
        other is not candidate
        and other is not owner
        and other.path == owner.path
        and other.start <= candidate.start <= candidate.end <= other.end
        for rows in catalog._owners.values()
        for other in rows
    )


def _one_class(
    catalog: FileCatalog, owner: _Declaration, parts: tuple[Sentence, ...], names: tuple[str, ...]
) -> bool:
    """The first name can describe an observation about the second class."""
    if len(parts) != 2 or parts[0].asked or not parts[1].asked:
        return False
    lead, question = parts
    if (
        "  " in lead.text
        or "  " in question.text
        or _ordered_anchors(lead.text) != names[:1]
        or lead.text.split().count(names[0]) != 1
        or _ordered_anchors(question.text) != names[1:]
        or _OTHER_OWNER.search(question.text)
        or class_request(lead.text)
        or re.search(r"\b(?:sources?|definitions?|implementations?)\b", question.text, re.I)
        or re.search(
            r"\b(?:also|another|too|together|both|each|plus|alongside|as well|"
            r"in addition|including|besides|with|next to|beside|paired|vs|versus|"
            r"additionally|previous|instead|excluding|except|neither|nor|references?|"
            r"callers?|callees?|targets?|outputs?|results?|path (?:of|to)|methods|"
            r"branch(?:es)?|forks?|checkouts?|revisions?|tags?|versions?|refs?|commits?|"
            r"main|master|releases?|snapshots?|worktrees?|builds?|repos?|repositor(?:y|ies)|"
            r"packages?|(?:sub)?(?:folders?|dirs?|director(?:y|ies)|trees?))\b",
            lead.text + " " + question.text,
            re.I,
        )
        or re.search(
            r"\b(?:files?|classes|method|modules?|optional|asked|ask|"
            r"answer|question|task|goal|request|scope|locating|finding|seeking)\b",
            lead.text,
            re.I,
        )
    ):
        return False
    if not _class_observation(lead.text, names[0]):
        return False
    text = question.action
    # Both forms bind the class as the subject of a single request.
    if role := class_role(text):
        # A passive subject can name an import or use in another file.
        if (
            role.name != names[1]
            or re.search(r"\b(?:where|how) (?!does )", text, re.I)
            or re.search(
                r"\b(?:is|was|are|were|get|gets|got|be|being|been|has|have|had|can|could|will|"
                r"would|should|may|might)\b",
                role.action,
                re.I,
            )
        ):
            return False
        action = role.action
    else:
        match = re.fullmatch(
            rf"(?i:which file contains (?:the )?){re.escape(names[1])} ([a-z]+(?: [a-z]+)*)",
            text,
        )
        # "The Widget check" could be a type test anywhere. Narrow a
        # comparison only when the requested type owns the equality method.
        if not match or not _equality_method(catalog, owner):
            return False
        action = match[1]
    # A transfer of data can specify when the operation runs. Other
    # time clauses can introduce another instruction for the reader.
    action = re.sub(
        r" (?:before|after) (?:sending|receiving|reading|writing|returning) "
        r"(?:an?|the) (?:request|response|message|data|value|payload)$",
        "",
        action,
    )
    # An event can have the class as its subject even when the code
    # acts on it. Accept direct operations on a separate, named object.
    shape = (
        (
            r"(?:read|write|load|store|save|send|return|emit|add|append|remove|"
            r"drop|strip|collapse|expand|normalize|convert|encode|decode|filter|"
            r"replace|merge|split|trim|parse|validate|format|copy|cache|update)s? "
            r"(?:the|an?|these|those|that|this|its) [a-z]+(?: [a-z]+)?"
        )
        if role
        else (
            r"comparison that (?:can )?(?:treats?|considers?|marks?|counts?) "
            r"(?:them|these|those) (?:as )?(?:equal|unequal|equivalent)"
        )
    )
    return (
        re.fullmatch(shape, action) is not None
        and not restricted_location(action)
        and not _MORE_ACTIONS.search(action)
        and not re.search(
            r"\b(?:and|or|but|then|not|never|no|so|yet|while|me|us|you|your|please|"
            r"before|after|during|once|until|when|follow|along|compared|against|across|to|for|by|"
            r"where|which|what|how|why|who|else|class(?:es)?)\b",
            action,
            re.I,
        )
    )


@dataclass(frozen=True, slots=True)
class _Declaration:
    path: str
    kind: str
    qualified: str
    name: str
    start: int = field(default=0, compare=False, repr=False)
    end: int = field(default=0, compare=False, repr=False)
    tier: str = field(default="", compare=False, repr=False)


def _typescript_contracts(path: str, rows: list[_Declaration]) -> list[_Declaration]:
    if not path.lower().endswith((".ts", ".tsx", ".mts", ".cts")):
        return []
    # Interface method signatures are functions in the listing. Match the full
    # owner within this file once, even when many namespaces reuse a class name.
    interfaces = {d.qualified.replace("::", ".") for d in rows if d.kind == "interface"}
    return [
        d
        for d in rows
        if d.kind in ("interface", "type")
        or (
            interfaces
            and d.kind in ("function", "method")
            and d.qualified.replace("::", ".").removesuffix("." + d.name.replace("::", "."))
            in interfaces
        )
    ]


def _module(path: str, rows: list[_Declaration], file: Mapping[str, Any]) -> Topic:
    size = file.get("size_bytes")
    return topic(
        path,
        ((r.name, r.qualified, r.kind) for r in rows),
        size_bytes=size if type(size) is int else None,
        loc=file["loc"],
    )


@dataclass(frozen=True, slots=True)
class FileCatalog:
    """A caller-owned snapshot for implementation triage at one commit.

    Keep it with the reader and repository that requested it. Lookups are local.
    Discard it on a change of reader, scope, index contents or checkout.
    """

    org: str
    namespace: str
    commit: str
    trace_run_id: str
    path_prefix: str
    extension: str
    _owners: Mapping[str, tuple[_Declaration, ...]] = field(repr=False)
    _modules: tuple[Topic, ...] = field(repr=False)

    _links: tuple[Link, ...] = field(default=(), repr=False)
    _contracts: frozenset[_Declaration] = field(default_factory=frozenset, repr=False)

    _locals: tuple[LocalFunction, ...] | None = field(default=(), repr=False)
    _orders: tuple[OrderSite, ...] = field(default=(), repr=False)
    _links_omitted: bool = field(default=False, repr=False)
    _excluded_python: frozenset[str] = field(default_factory=frozenset, repr=False)

    def _matches(self, name: str, *, stored: bool = False) -> list[_Declaration]:
        leaf = name.rsplit(".", 1)[-1]
        # A quoted method can include separators and share a qualified name
        # with a nested declaration under a different key.
        groups = self._owners.values() if stored else (self._owners.get(leaf, ()),)
        return [
            row
            for group in groups
            for row in group
            if ("." + row.qualified.replace("::", ".")).endswith("." + name)
        ]

    @property
    def source_paths(self) -> tuple[str, ...]:
        """All required implementation paths, or () if the listing cannot take sources."""
        return source_paths(self._modules) if len(self._modules) <= _FILES else ()

    def _before_source(self, query: str) -> tuple[str, ...]:
        # A name match cannot verify the requested operations.
        if file_encoders.paths(self, query) is not None:
            return ()
        if file_path_builders.needs_join(self, query):
            return ()
        paths = self.shortlist(query, expected_commit=self.commit)
        if paths:
            command = source_command(query, self._owners)
            if file_class_operands.needs_verification(self, command) or (
                file_class_handlers.needs_verification(self, command)
                and _available(self) is not None
            ):
                return ()
        return paths

    def source_paths_for(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Return source paths for a possible local lookup or live preview check.

        An empty tuple skips the local source lookup. A live preview can
        supply more evidence and let a deferred reader check the source.
        """
        if type(query) is not str or expected_commit != self.commit:
            return ()
        query = query.strip()
        if not query or len(query) > 256 or self._before_source(query):
            return ()
        paths = self.source_paths
        return (
            paths
            if paths and can_use_sources(source_command(query, self._owners), paths, self)
            else ()
        )

    def with_sources(
        self, sources: Mapping[str, str], *, expected_commit: str
    ) -> SourceCatalog | None:
        """Index the caller's authorized, unmodified checkout in memory, or return None.

        Check repository, revision and access before supplying the complete texts.
        The listing can confirm byte and line counts but cannot verify file contents.
        """
        return source_catalog(self, sources, expected_commit)

    def defer_sources(
        self,
        read_at_commit: Callable[[str, tuple[str, ...]], Mapping[str, str]],
        *,
        expected_commit: str,
    ) -> DeferredSources | None:
        """Delay the full read until a local question or live preview can use it.

        The reader must verify access to this checkout at the requested commit.
        It can run in a worker thread during file_selection. Keep the result only
        for this reader, scope and checkout, like the catalog itself.
        """
        if expected_commit != self.commit or not (paths := self.source_paths):
            return None
        return DeferredSources(self, paths, read_at_commit)

    def _contract_at(self, path: str, name: str) -> bool:
        # Topic and passage matching can fold case even for an explicit name.
        folded = name.lower()
        return any(d.path == path and d.name.lower() == folded for d in self._contracts)

    def _linked(self, anchors: tuple[str, ...]) -> tuple[str, ...]:
        """Use a path for each distinct named endpoint, preserving mention order."""
        if not 2 <= len(anchors) <= 3:
            return ()
        owners: list[str] = []
        for name in anchors:
            paths = {r.path for r in self._matches(name)}
            if len(paths) != 1:
                return ()
            owners.append(next(iter(paths)))
        return tuple(owners) if len(set(owners)) == len(owners) else ()

    def _class_owner(self, name: str) -> _Declaration | None:
        # A Java constructor shares the class name and has its own row.
        rows = self._matches(name)
        owners = [r for r in rows if r.kind == "class"]
        if len(owners) != 1:
            return None
        owner = owners[0]
        module = owner.path.rpartition(".")[0].replace("/", ".")
        if owner.qualified != module + "::" + name:
            return None
        if not all(
            r is owner
            or (
                owner.path.endswith(".java")
                and r.kind in ("function", "method")
                and r.qualified == owner.qualified + "." + name
                and owner.start < r.start <= r.end <= owner.end
            )
            for r in rows
        ):
            return None
        return owner

    def _unresolved_definitions(
        self, parts: tuple[Sentence, ...], anchors: tuple[str, ...]
    ) -> bool:
        """A report may name both endpoints of one request for their locations."""
        actions = []
        requests = []
        for part in parts:
            # A member such as Query.where cannot turn a report into a question.
            action = re.sub(r"\w+(?:(?:\.|::)\w+)+", "@", part.action)
            actions.append(action)
            if part.asked or _REQUEST.search(action) or _DEFINITION_INTENT.match(action):
                requests.append(action)
        if len(parts) > 1 and any(_DEFINITION_INTENT.search(s) for s in requests or actions):
            return True
        if len(anchors) > 1 and any(_WHERE_IMPLEMENTED.search(s) for s in requests):
            return any(not self._definition(name, True) for name in anchors)
        return False

    def _definition(self, name: str, implementation: bool) -> tuple[str, ...] | None:
        """Return None for prose and () for an exact name without a unique owner."""
        # Root packages and hyphenated modules can only match their stored spelling.
        stored = _is_package_reference(name)
        if stored or looks_named(name):
            normalized = name.replace("::", ".")
            if self._locals is None and "." in normalized:
                return ()
            if self._locals and "." in normalized:
                scoped = [
                    d
                    for d in self._locals
                    if ("." + d.qualified.replace("::", ".")).endswith("." + normalized)
                ]
                if scoped:
                    # A quoted method can have the same address under a different key.
                    if len(scoped) != 1 or (stored and scoped[0].qualified != name):
                        return ()
                    if self._matches(normalized, stored=True):
                        return ()
                    return (scoped[0].path,)
            matches = self._matches(normalized, stored=stored)
            if stored and not any(d.qualified == name for d in matches):
                return ()
            # A contract and the code implementing it can live in different files.
            if implementation and any(
                d.kind != "function" or d in self._contracts for d in matches
            ):
                return ()
            paths = {d.path for d in matches}
            return tuple(paths) if len(paths) == 1 else ()
        return None

    def _missing_class(self, query: str, paths: tuple[str, ...]) -> bool:
        if len(paths) != 1 or not (roles := class_roles(inline_names(query, self._owners))):
            return False
        # Two requested classes can share a file. Only reject a single
        # suggestion if a named class is indexed elsewhere.
        for role in roles:
            owners = {d.path for d in self._owners.get(role.name, ()) if d.kind == "class"}
            if owners and paths[0] not in owners:
                return True
        return False

    def shortlist(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Return candidate paths or () to ask the live index. No network or model calls."""
        query = query.strip()
        if (
            self.commit != expected_commit
            or not query
            or len(query) > 256
            or not query.isascii()
            or not query.isprintable()
        ):
            return ()
        # Interpret the same names here and in source checks. Otherwise an
        # input or return type in inline code can pass for a requested file.
        query = inline_names(query, self._owners)
        name, implementation = definition_reference(query)
        if (exact := self._definition(name, implementation)) is not None:
            return exact
        parts = sentences(query)
        if not parts:
            return ()
        if len(parts) > 1:
            owners: list[str] = []
            for part in parts:
                action = re.sub(r"^show\s+me\s+", "show ", part.action, flags=re.I)
                target, needs_implementation = definition_reference(action)
                if target == action:
                    continue
                owner = self._definition(target, needs_implementation)
                if not owner:
                    return ()
                owners.extend(owner)
            if owners:
                # A partial list of names cannot answer the remaining requests.
                if len(set(owners)) != len(parts):
                    return ()
                return _locations(query, tuple(owners))
        original = query
        query = join_locations(query)
        if (
            file_dispatch.needs_order(query)
            or file_query_values.query_request(original, self) is not None
            or response_header(query, self)
            or needs_recovery(query, self)
            or file_composition.requested(self, query)
            or file_field_writes.requested(self, query)
            or reports_tie(query, self._owners)
            or names_boundary(query)
            or needs_condition(self, query)
            or file_factory_defaults.paths(self, query) is not None
        ):
            return ()
        anchors = _ordered_anchors(query)
        # A titlecase class can be the subject of a checked decision even
        # when the identifier scanner found no compound name.
        if self._unresolved_definitions(parts, anchors) or class_question(self, query):
            return ()
        if anchors:
            if (
                contextual_names(query, anchors)
                or diagnostic_names(query)
                or string_request(self, query, named=True) is not None
            ):
                return ()
            named = self._linked(anchors)
            if len(named) == 2 and reported_owner(self, query):
                return ()
            choices = named or connected(query, anchors, self._owners, self._links)
            if names_annotation(query, choices) or self._missing_class(query, choices):
                return ()
            paths = _locations(original, choices)
            # Only narrow a pair the catalog could already suggest. A
            # method or variable of the same name is not a class owner.
            if (
                paths
                and len(named) == 2
                and self._class_owner(anchors[0])
                and (subject := self._class_owner(anchors[1]))
                and _one_class(self, subject, parts, anchors)
            ):
                return _locations(original, paths[1:])
            return paths
        if query.isidentifier():
            matches = self._matches(query)
            if matches:
                # For a bare verb, the module function can wrap same-named methods.
                top = [
                    d.path
                    for d in matches
                    if d.path.endswith(".py")
                    and d.kind == "function"
                    and d.qualified == d.path[:-3].replace("/", ".") + "::" + query
                ]
                return tuple(top) if len(top) == 1 and len(matches) > 1 else ()
        if needs_copy(query, self) or string_request(self, query) is not None:
            return ()
        answer = _locations(original, match(self._modules, query)) or _locations(
            original, connected(query, (), self._owners, self._links)
        )
        if len(answer) == 1 and any(
            m.path == answer[0] and _missing_action(query, m.stem, m.names) for m in self._modules
        ):
            return ()
        # A lowercase request can match the filename of the contract itself.
        if self._missing_class(query, answer) or (
            implementation and any(self._contract_at(path, name) for path in answer)
        ):
            return ()
        return (
            () if names_annotation(query, answer) or split_matcher(query, answer, self) else answer
        )


def _declaration(path: str, loc: int, row: Any) -> _Declaration | None:
    if not isinstance(row, Mapping):
        return None
    name, qualified, kind = row.get("name"), row.get("qualified_name"), row.get("kind")
    start, end = row.get("start_line"), row.get("end_line")
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or not 0 < len(name) <= 1024
        or not isinstance(qualified, str)
        or not qualified.isprintable()
        or not 0 < len(qualified) <= 2048
        or not isinstance(kind, str)
        or kind
        not in (
            "function",
            "method",
            "class",
            "struct",
            "interface",
            "enum",
            "type",
            "record",
            "fixture",
            "trait",
        )
        or row.get("tier") not in ("treesitter", "scip")
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end <= loc
    ):
        return None
    return _Declaration(path, kind, qualified, name, start, end, row["tier"])


def _file(row: Any) -> tuple[str, list[_Declaration]] | None:
    if not isinstance(row, Mapping):
        return None
    path, loc, revision = row.get("path"), row.get("loc"), row.get("indexed_commit")
    declarations = row.get("declarations")
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or not repository_path(path)
        or type(loc) is not int
        or not 0 <= loc < 2**32
        or not isinstance(revision, str)
        or not _SHA.fullmatch(revision)
        or not isinstance(declarations, list)
        or len(declarations) > _ROWS
    ):
        return None
    records: list[_Declaration] = []
    for item in declarations:
        definition = _declaration(path, loc, item)
        if definition is None:
            return None
        records.append(definition)
    return path, records


def catalog_request(org: str, namespace: str, path_prefix: str, extension: str) -> dict[str, Any]:
    if not namespace or namespace == "-" or namespace != namespace.strip():
        raise ValueError("a file catalog needs a code namespace")
    if extension and not re.fullmatch(r"\.[a-zA-Z0-9][a-zA-Z0-9_+-]{0,24}", extension):
        raise ValueError("expected a file extension such as .go")
    if path_prefix and (
        not path_prefix.endswith("/")
        or len(path_prefix) > 500
        or not repository_path(path_prefix[:-1])
    ):
        raise ValueError("expected a relative directory prefix with a trailing slash")
    request: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "glob": "**/*" + extension if extension else "**",
        "limit": _FILES,
        "include_declarations": True,
    }
    if path_prefix:
        request["path_prefix"] = path_prefix
    return request


def from_files(
    org: str,
    namespace: str,
    reply: Mapping[str, Any],
    *,
    path_prefix: str = "",
    extension: str = "",
    include_links: bool = False,
) -> FileCatalog | None:
    """A missing or cut file could contain a conflicting declaration."""
    files, state = reply.get("files"), reply.get("as_of")
    trace = reply.get("trace_run_id", "")
    if (
        not _complete(reply)
        or reply.get("note")
        or reply.get("cut") is not None
        or reply.get("set_changed")
        or reply.get("ignored_args")
        or reply.get("namespaces_unread_count")
        or reply.get("degraded")
        or reply.get("not_covered")
        or reply.get("namespace", namespace) != namespace
        or reply.get("org", org) != org
        or not isinstance(files, list)
        or not 1 <= len(files) <= _FILES
        or type(reply.get("total")) is not int
        or reply["total"] != len(files)
        or reply.get("truncated") is not False
        or not isinstance(state, Mapping)
        or state.get("status") != "fresh"
        or not isinstance(commit := state.get("commit"), str)
        or not _SHA.fullmatch(commit)
        or not isinstance(trace, str)
    ):
        return None
    owners: dict[str, list[_Declaration]] = defaultdict(list)
    contracts: set[_Declaration] = set()
    modules: list[Topic] = []
    by_file: list[list[_Declaration]] = []
    paths: set[str] = set()
    excluded_python: set[str] = set()
    count = 0
    for row in files:
        checked = _file(row)
        if checked is None:
            return None
        path, records = checked
        count += len(records)
        if (
            path in paths
            or count > _ROWS
            or not path.startswith(path_prefix)
            or not path.endswith(extension)
            or row.get("namespace", namespace) != namespace
            or row.get("org", org) != org
        ):
            return None
        paths.add(path)
        by_file.append(records)
        if implementation_path(path):
            contracts.update(_typescript_contracts(path, records))
            modules.append(_module(path, records, row))
            for record in records:
                owners[record.name].append(record)
        elif include_links and path.endswith(".py"):
            # A file omitted from ranking can still shadow an import.
            excluded_python.add(path)
    if not owners:
        return None
    by_name = MappingProxyType({k: tuple(v) for k, v in owners.items()})
    return FileCatalog(
        org,
        namespace,
        commit,
        trace,
        path_prefix,
        extension,
        by_name,
        tuple(modules),
        read_links(files, by_file) if include_links else (),
        frozenset(contracts),
        read_scopes(files, _ROWS - count) if include_links else (),
        read_orders(by_name),
        # Missing everywhere is distinct from empty, mixed or malformed rows.
        _links_omitted=include_links
        and not path_prefix
        and all("links" not in row for row in files),
        _excluded_python=frozenset(excluded_python),
    )
