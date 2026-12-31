"""Resolve an implementation file before spending a model call on file selection."""

from __future__ import annotations

import ast
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from keyword import iskeyword
from pathlib import PurePosixPath
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from loom.file_annotations import names_annotation
from loom.file_intent import (
    _COMMAND,
    _SEPARATOR,
    cached_filter,
    class_roles,
    class_subject,
    command_text,
    coordinated_actions,
    inline_names,
    location_request,
    pair_text,
    registration_order,
    sentences,
    simple_report,
)
from loom.file_scopes import script_source
from loom.pointers import _TEST_PATH, DOC_WORDS, TEST_WORDS, implementation_path

if TYPE_CHECKING:
    from loom.file_sources import SourceCatalog


class PreviewEvidence(NamedTuple):
    """Function names and one-based source lines to inspect in one preview file."""

    path: str
    names: tuple[str, ...]
    lines: tuple[int, ...]


class LinkedPair(NamedTuple):
    """One possible cross-file call. A unique name alone cannot establish binding."""

    caller: str
    target: str
    basis: Literal["indexed_call", "unique_name"]


@dataclass(frozen=True)
class FileSelection:
    """One indexed definition or a search preview for the caller to judge.

    Keep the original replies for inspection and outcome reporting. The
    previews tuple holds all search replies in order. Only preview is used
    for suggestions. When path is None it may be partial or abstain.
    """

    path: str | None
    definition: dict[str, Any] | None
    preview: dict[str, Any] | None
    shortlist: tuple[str, ...]
    previews: tuple[dict[str, Any], ...] = field(
        default=(), kw_only=True, compare=False, repr=False
    )
    # Single-namespace replies can omit the namespace from every hit.
    _namespace: str = field(default="", kw_only=True, compare=False, repr=False)

    _request: tuple[str, bytes] | None = field(
        default=None, kw_only=True, compare=False, repr=False
    )

    def linked_pair(
        self, query: str, *, sources: SourceCatalog, expected_commit: str
    ) -> LinkedPair | None:
        """Suggest a caller and a possible target for two related questions.

        Use the same reader's complete, authorized source catalog at the
        preview commit. The pair guides inspection and may reach outside
        the preview. It leaves the original shortlist and replies intact.
        """
        from loom.file_linked_preview import Assessment

        preview = self._catalog_preview(query, sources, expected_commit)
        return Assessment(query.strip(), sources, preview).pair if preview else None

    def candidate_lines(
        self, query: str, *, sources: SourceCatalog, texts: Mapping[str, str], expected_commit: str
    ) -> tuple[tuple[str, tuple[int, ...]], ...]:
        """Compare local implementation candidates on an open preview.

        Supply the same authorized text used for the source catalog. Each
        candidate has up to three one-based line numbers. The set can
        include new files. Inspect them before making a selection.
        """
        return self._inspect_preview(query, sources, texts, expected_commit, pair_first=False)[1]

    def inspect_preview(
        self, query: str, *, sources: SourceCatalog, texts: Mapping[str, str], expected_commit: str
    ) -> tuple[LinkedPair | None, tuple[tuple[str, tuple[int, ...]], ...]]:
        """Try a linked pair first, then compare lines if the preview stays open.

        Supply the same reader's complete catalog and source texts at the
        preview commit. Rankings are shared only during this call. A pair
        is a reading suggestion and takes precedence over candidate lines.
        """
        return self._inspect_preview(query, sources, texts, expected_commit, pair_first=True)

    def _inspect_preview(
        self,
        query: str,
        sources: SourceCatalog,
        texts: Mapping[str, str],
        expected_commit: str,
        *,
        pair_first: bool,
    ) -> tuple[LinkedPair | None, tuple[tuple[str, tuple[int, ...]], ...]]:
        from loom.file_candidate_lines import suggest
        from loom.file_linked_preview import Assessment

        if not isinstance(texts, Mapping):
            return None, ()
        preview = self._catalog_preview(query, sources, expected_commit, test_hits=True)
        if not preview or not self.preview:
            return None, ()
        request = Assessment(query.strip(), sources, preview)
        # A test-only preview can suggest implementation lines but never a pair.
        if pair_first and not all(_TEST_PATH.search(p) for p in preview) and request.pair:
            return request.pair, ()
        openings = {row["path"]: dict(row) for row in self.preview["results"]}
        python_preview = (
            pair_first
            and not sources.catalog._links_omitted
            and all(p.endswith(".py") and not _TEST_PATH.search(p) for p in preview)
        )
        if python_preview and sources._declaration_sites:
            from loom import file_constructor_preview, file_exception_preview, file_result_preview

            if pair := file_exception_preview.suggest(request, texts, openings):
                return pair, ()
            if len(preview) >= 2:
                if pair := file_result_preview.suggest(request, texts, openings):
                    return pair, ()
                if pair := file_constructor_preview.suggest(request, texts, openings):
                    return pair, ()
        if python_preview and len(preview) >= 2 and sources.catalog._links:
            from loom import file_wrapper_preview

            if pair := file_wrapper_preview.suggest(request, texts, openings):
                return pair, ()
        if (
            pair_first
            and len(preview) == 1
            and next(iter(preview)).endswith(".go")
            and sources.catalog._links
        ):
            from loom import file_callback_preview

            if pair := file_callback_preview.suggest(request, texts, openings):
                return pair, ()
        result = suggest(request, texts, openings, pair_first=pair_first)
        if not result and sources.catalog._links and "__getattr__" in sources.catalog._owners:
            from loom import file_attribute_preview

            result = file_attribute_preview.suggest(request, texts, openings)
        return (result, ()) if isinstance(result, LinkedPair) else (None, result)

    def _catalog_preview(
        self, query: str, sources: SourceCatalog, expected_commit: str, *, test_hits: bool = False
    ) -> dict[str, str]:
        from loom.file_preview_lines import _display_files
        from loom.file_sources import SourceCatalog, _digest

        if (
            type(query) is not str
            or not isinstance(sources, SourceCatalog)
            or self.shortlist
            or self.path is not None
            or self.definition is not None
            or not isinstance(self.preview, Mapping)
            or not self._namespace
            or sources.catalog.path_prefix
            or self.preview.get("org", sources.catalog.org) != sources.catalog.org
            or self.preview.get("namespace", self._namespace) != self._namespace
            or self._namespace != sources.catalog.namespace
            or sources.catalog.commit != expected_commit
        ):
            return {}
        query = query.strip()
        if not 1 <= len(query) <= 256 or not query.isprintable():
            return {}
        if self._request != (sources.catalog.org, _digest(query)):
            return {}
        files = _display_files(
            self._namespace,
            self.preview,
            expected_commit,
            org=sources.catalog.org,
            test_hits=test_hits,
        )
        if test_hits and files and all(_TEST_PATH.search(p) for p in files):
            return files
        if (
            not files
            or any(not p.endswith(sources.catalog.extension) for p in files)
            or not files.keys() <= {m.path for m in sources.catalog._modules}
        ):
            return {}
        return files

    def preview_evidence(
        self, query: str, *, sources: SourceCatalog, texts: Mapping[str, str], expected_commit: str
    ) -> tuple[PreviewEvidence, ...]:
        """Compare functions and lines for two questions after an observation.

        Use on an open preview with the same authorized text and commit as
        the source catalog. The original candidate order stays intact.
        Names and lines are independent reading hints, not a call chain.
        """
        from loom.file_preview_evidence import suggest

        if not isinstance(texts, Mapping):
            return ()
        preview = self._catalog_preview(query, sources, expected_commit)
        if not preview or not self.preview:
            return ()
        openings = {row["path"]: dict(row) for row in self.preview["results"]}
        return suggest(query.strip(), sources, texts, tuple(preview), openings)

    def preview_lines(
        self,
        query: str,
        *,
        namespace: str,
        sources: Mapping[str, str],
        expected_commit: str,
    ) -> tuple[tuple[str, tuple[int, ...]], ...]:
        """Suggest lines to display for an open choice, or () to keep the preview.

        Supply the same reader's authorized source text at the specified commit.
        The result keeps the implementation paths in rank order. Line numbers
        start at one and can have gaps. The preview and shortlist stay intact.
        """
        if (
            self.path is not None
            or self.shortlist
            or self.definition is not None
            or not self.preview
            or not namespace
            or namespace != self._namespace
        ):
            return ()
        from loom.file_preview_lines import suggest

        return suggest(query, namespace, self.preview, sources, expected_commit)


def definition_request(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "include_body": False,
        "include_history": False,
        "include_relationships": False,
        "include_examples": False,
        "include_lessons": False,
        "lead": False,
    }


def preview_request(query: str) -> dict[str, Any]:
    return {
        "query": query,
        "bodies": "preview",
        "top_k": 8,
        "annotate": False,
        "include_lessons": False,
        "llm_legs": "none",
        "rerank": "none",
    }


def repository_path(path: str) -> bool:
    """A single repository-relative file name safe to display on its own line."""
    return (
        path.isprintable()
        and path == path.strip()
        and not path.startswith(("-", "~"))
        and "\\" not in path
        and ":" not in path
        and all(part not in ("", ".", "..", ".git") for part in path.split("/"))
    )


def looks_named(query: str) -> bool:
    """A single ordinary lowercase word is often a topic."""
    parts = query.replace("::", ".").split(".")
    return all(p.isidentifier() for p in parts) and (
        len(parts) > 1 or "_" in query or any(c.isupper() for c in query)
    )


_PACKAGE = re.compile(r"(?:/\.)?[a-zA-Z_]\w*(?:[.-]\w+)*::[a-zA-Z_]\w*(?:(?:\.|::)[a-zA-Z_]\w*)*")


def _is_package_reference(name: str) -> bool:
    return (name.startswith("/.") or "-" in name) and _PACKAGE.fullmatch(name) is not None


def _complete(reply: Mapping[str, Any]) -> bool:
    coverage, state = reply.get("coverage", {}), reply.get("as_of", {})
    return (
        reply.get("epistemic") != "partial"
        and not any(
            reply.get(k) for k in ("partial", "fanout", "abstain", "truncated", "legs_timed_out")
        )
        and isinstance(coverage, Mapping)
        and coverage.get("complete") is not False
        and isinstance(state, Mapping)
        and not state.get("stale")
        and not any(
            state.get(k) for k in ("memo_stale", "page_stale", "page_fallback", "failing_tiers")
        )
        and state.get("status", "fresh") == "fresh"
    )


def exact_path(query: str, namespace: str, reply: Mapping[str, Any]) -> str | None:
    """Reject alternate resolutions, including a same-named symbol in another scope."""
    definitions = reply.get("definitions")
    if (
        not isinstance(definitions, list)
        or len(definitions) != 1
        or reply.get("ambiguous") is not False
        or not _complete(reply)
        or reply.get("candidates")
        or reply.get("resolved_by")
    ):
        return None
    row = definitions[0]
    if not isinstance(row, Mapping) or row.get("namespace") not in (None, "", namespace):
        return None
    path, name = row.get("path"), row.get("symbol")
    start, end = row.get("start_line"), row.get("end_line")
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or not repository_path(path)
        or not isinstance(name, str)
        or row.get("kind") != "symbol"
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end < 2**32
        or not implementation_path(path)
    ):
        return None
    requested = query.replace("::", ".")
    resolved = name.replace("::", ".")
    return path if resolved == requested or resolved.endswith("." + requested) else None


def _terms(text: str) -> set[str]:
    return {word.lower().removesuffix("s") for word in re.findall("[a-zA-Z]{3,}", text)}


def _named_files(anchors: set[str], candidates: dict[str, str]) -> tuple[str, ...]:
    """Use distinct source owners. An ambiguous member alone can't add a file."""
    matches = [
        {path for path, symbol in candidates.items() if f".{name}." in f".{symbol}."}
        for name in anchors
    ]
    owners = {next(iter(paths)) for paths in matches if len(paths) == 1}
    if len(owners) < 2 or not all(paths & owners for paths in matches):
        return ()
    return tuple(path for path in candidates if path in owners)


_DEFINITION_REQUEST = (
    r"(?:where\s+is\s+({name})\s+(?:defined|declared|implemented)"
    r"|(?:(?:which|what)\s+file\s+(?:defines|declares|implements)"
    r"|(?:show|find|locate|where\s+is)\s+(?:the\s+)?(?:definition|declaration|implementation)\s+of)"
    r"\s+({name}))"
)
_REFERENCE = r"[a-z_]\w*(?:(?:::|\.)[a-z_]\w*)*(?:\(\))?"
_DEFINITION_QUESTION = re.compile(
    _DEFINITION_REQUEST.format(name=rf"(?:`{_REFERENCE}`|{_REFERENCE})") + r"[.?]?", re.I
)


def definition_reference(query: str) -> tuple[str, bool]:
    """Return the name and whether the question asks for an implementation."""
    match = _DEFINITION_QUESTION.fullmatch(query)
    if not match:
        return query, False
    # A qualified name can itself contain the word "implementation".
    start, end = match.span(1 if match[1] else 2)
    name = query[start:end].strip("`").removesuffix("()")
    return name, "implement" in (query[:start] + query[end:]).lower()


_EXCLUSION = re.compile(
    r"(?<!\.)(?<!::)\b(?:without|except|excluding|but\s+not|rather\s+than|instead\s+of)\b|,\s*not\b",
    re.I,
)
_SEPARATE_REQUEST = re.compile(
    r"(?<!\.)(?<!::)\b(?:tests|test\s+(?:for|of|cases?|suites?)|fixtures?|examples?|"
    r"docs?|documentation|documented|tutorials?|readme|unless|"
    r"(?:and|or)\s+(?:how|why|what|which|where|who))\b",
    re.I,
)
_CONDITION = re.compile(
    r"(?<!\.)(?<!::)\b(?:if|when|whenever|provided|assuming|while|whereas|although|though|but)\b",
    re.I,
)


_QUESTION_START = re.compile(r"(?:how|why|what|which|where|who|find|show|locate)\b", re.I)
_QUESTION_WORDS = frozenset("where when what which who whom whose why how from with into".split())
_COMMON_WORDS = _QUESTION_WORDS | frozenset(
    "does that this will would could should have then".split()
)


def _separate_request(query: str) -> bool:
    # "Message dispatch" can be one topic. "read_frame for retries" has a qualifier.
    definition = _DEFINITION_QUESTION.match(query)
    return bool(
        _EXCLUSION.search(query)
        or _SEPARATE_REQUEST.search(query)
        or "?" in query.rstrip()[:-1]
        or sum(bool(_QUESTION_START.match(s.strip())) for s in re.split(r"[.!;]\s+", query)) > 1
        or (
            definition
            and re.match(
                r"\s+(?:for|in|with|when|under|during|on|after|before)\b",
                query[definition.end() :],
                re.I,
            )
        )
    )


def _needs_context(query: str) -> bool:
    """One matching name cannot settle a condition or identify a test or document."""
    if query.isidentifier() or _DEFINITION_QUESTION.fullmatch(query.strip()):
        return False
    return _separate_request(query) or bool(_CONDITION.search(query))


_LOCATE = re.compile(
    r"(?:^|,\s+)(?:please\s+)?(?:find|locate|identify|show|list|point(?: me)? to)\s+", re.I
)
_LIST_REPORT = re.compile(
    r"list [a-z]+ing(?: (?:for|of|in|on|with) (?:the )?[a-z]+)? "
    r"(?:fails|failed|breaks|crashes|crashed|hangs|stalls)",
    re.I,
)
_SECOND_ROLE = re.compile(
    r"\band\s+(?:the|an?|its)\s+(?:[a-z_-]+\s+){0,3}"
    r"(?:helper|method|function|class|constructor|manager|handler|caller|callback|definition"
    r"|implementation|check|guard|logic|code|loop|branch)\s+(?:that|which|[a-z]+ing)\b",
    re.I | re.ASCII,
)
_JOINED_INPUTS = re.compile(
    r"\b(?:that|which|when|if|while|unless|taking|accepting|receiving)\b[^,]*\bboth "
    r"(?:(?!and\b)[\w-]+ +)+$",
    re.I,
)


def _partial_match(query: str, row: Mapping[str, Any]) -> bool:
    """One opening must cover the request, even when the report names a file."""
    parts = sentences(" ".join(query.split()) if len(query) <= 256 else query)
    for index, part in enumerate(parts):
        action = part.action
        lead = ""
        if command := _LOCATE.search(action):
            # A method can take both a value and a callback. Only the first
            # conjunction joins those inputs.
            if any(
                not _JOINED_INPUTS.search(action, command.end(), second.start())
                for second in _SECOND_ROLE.finditer(action, command.end())
            ):
                return True
            lead, action = action[: command.start()], action[command.start() :]
        elif request := location_request(action):
            lead, action = request
        elif not (_QUESTION_START.match(action) or _COMMAND.match(action)):
            before, comma, after = action.rpartition(",")
            if not comma or not _QUESTION_START.match(after.lstrip()):
                continue
            lead, action = before, after
        # A possessive can point back to the object named in the report.
        if row["symbol"] or re.search(r"\b(?:its|their)\b", action, re.I):
            continue
        stem = PurePosixPath(row["path"]).stem.strip("_").lower()
        report = " ".join([*(p.text for p in parts[:index]), lead])
        if _mentions_stem(report, stem) and not _mentions_stem(action, stem):
            return True
    return False


def _supports_question(query: str, rows: list[Any], path: str) -> bool:
    """A verified opening can corroborate both sides of one condition."""
    row = next(row for row in rows if row["path"] == path)
    if _partial_match(query, row):
        return False
    if not _needs_context(query):
        return True
    parts = _CONDITION.split(query)
    if len(parts) != 2 or _separate_request(query):
        return False
    opening = row["body"]
    words = {word.lower() for word in re.findall("[a-zA-Z]{4,}", opening)} - _COMMON_WORDS
    left, right = (words & set(re.findall("[a-z]{4,}", part.lower())) for part in parts)
    return bool(left and right - left)


_DESCRIBED = re.compile(
    r"\s*(?:please\s+)?(?:find|locate|identify|show(?:\s+me)?|where\s+is)\s+"
    r"(?:(?:the|an?)\s+)?([a-z-]+(?:\s+[a-z-]+)*?)\s+(?:that|which)\b",
    re.I,
)
_WALK = re.compile(
    r"(?:find|locate|identify|where is|which) (?:the |a )?"
    r"((?:recursive|depth[ -]first) (?:walk|traversal|search)) (?:that |which )?"
    r"(?:tracks|carries|passes|maintains|keeps track of) (?:the )?([a-z]+) ([a-z]+)"
    r"(?: (?:to|in|for|when|even for) (?:a |the )?(?:nested )?([a-z]+) "
    r"(?:is )?used as (?:a |the )?([a-z]+))?[.?]?",
    re.ASCII | re.I,
)


def _mentions_stem(text: str, stem: str) -> bool:
    key = _root(stem)
    return any(
        _root(word) == key or (len(stem) >= 4 and word.startswith(stem.lower()))
        for word in re.findall("[a-z]{3,}", text.lower())
    )


def _incidental_file(query: str, stem: str, names: set[str] | frozenset[str] = frozenset()) -> bool:
    """A name only in the target of a later action may identify the wrong file."""
    # In "find the batch exporter that writes to the ledger", a file named
    # ledger needs some declaration evidence for the exporter itself.
    # A request preface must not hide the subject. Strip it for this veto
    # only, since two bare words can also match a file and a declaration.
    command = command_text(query)
    if description := _DESCRIBED.match(command) or _WALK.fullmatch(command):
        subject = _parts(description[1])
        if (
            len(subject) >= 2
            and subject.isdisjoint(names)
            and not _mentions_stem(description[1], stem)
        ):
            return True
    first, *later = re.split(r"\b(?:and|or|then)\b", query, flags=re.I)
    if not later:
        return False
    # In "decode a frame and save it in the ledger", the ledger can
    # receive the result without implementing either operation.
    subjects = [first]
    for part in later:
        subjects.append(
            re.split(r"\b(?:in|into|to|for|from|on|with)\b", part, maxsplit=1, flags=re.I)[0]
        )
    return not _mentions_stem(" ".join(subjects), stem)


_CONNECTIVES = _COMMON_WORDS | frozenset("and the for per but via are has was its not nor".split())
_REFERENCE_WORD = re.compile(
    r"\b(?:it|its|they|their|them|this|that|those|these|there|such)\b", re.I
)
_ROLE_NOUN = r"(?:function|method|helper|check|guard|handler|code|file|module)"
_OPERATION = re.compile(
    rf"(?:(?:which|what) {_ROLE_NOUN} |"
    rf"(?:(?:where )?is (?:there )?)?(?:(?:the|an?) )?{_ROLE_NOUN} (?:that|which|to) |"
    r"(?:where|how) (?:does|did) (?:the|an?) (?:service|server|app|client|system|program) )"
    r"([a-z]{3,}) (.+)",
    re.I,
)


def _reported_operation(match: re.Match[str], names: set[str] | frozenset[str]) -> str:
    """Compare an explicit verb, excluding the actor and the name of the file."""
    verb = match[1].lower()
    if len(verb) > 4 and verb.endswith("ies"):
        verb = verb[:-3] + "y"
    elif verb.endswith(("xes", "ches", "shes", "zzes")):
        verb = verb[:-2]
    verb = _root(verb)
    objects = {_root(w) for w in re.findall("[a-z]{3,}", match[2].lower()) if w not in _CONNECTIVES}
    return verb if objects and names.isdisjoint(objects | {verb}) else ""


def _competing_declaration(
    query: str,
    stem: str,
    names: set[str] | frozenset[str],
    others: Iterable[tuple[str, ...]],
) -> bool:
    """A filename can name the subject while a different declaration names the action."""
    parts = sentences(query)
    # "List" can name the subject of an opening report. A cache question
    # still needs to rule out a second request before using that report.
    cache_question = len(parts) > 1 and cached_filter(parts[-1].action) is not None
    requests = [
        part.action
        for part in parts
        if part.asked
        or _QUESTION_START.match(part.action)
        or _COMMAND.match(part.action)
        or (
            _LOCATE.match(part.action)
            and (part is parts[-1] or (cache_question and not _LIST_REPORT.fullmatch(part.text)))
        )
    ]
    if len(requests) > 1 and cache_question:
        return True
    if len(requests) != 1 or _DEFINITION_QUESTION.fullmatch(requests[0]):
        return False
    action = requests[0]
    if command := _LOCATE.match(action) or _COMMAND.match(action):
        action = action[command.end() :]
    words = set(re.findall("[a-z]{4,}", action.lower())) - _COMMON_WORDS
    details = {_root(w) for w in words if not (len(stem) >= 4 and w.startswith(stem))}
    details.discard(_root(stem))
    compound = len(details) >= 2 and details.isdisjoint(names)
    verb = ""
    if (
        len(parts) == 2
        and parts[1].action == requests[0]
        and _mentions_stem(parts[0].text, stem)
        and not _mentions_stem(action, stem)
    ):
        # A filename from the report cannot establish an order between
        # actions. Require declaration evidence on both sides of the event.
        action = re.sub(
            r"^(?:(?:me|us) (?:to )?|to )", "", " ".join(action.split()), count=1, flags=re.I
        )
        # Shared nouns do not prove that the complete collection
        # was cached before the filter ran.
        if cache_question or (action != requests[0] and cached_filter(action)):
            return True
        # The relative pronoun in "the function that" refers to the
        # requested function. Only its arguments can refer to the report.
        operation = _OPERATION.fullmatch(action)
        if not _REFERENCE_WORD.search(operation[2] if operation else action):
            evidence = " ".join(operation.groups()) if operation else action
            steps = re.split(r"\b(?:before|after)\b", evidence, flags=re.I)
            if len(steps) == 2 and any(
                names.isdisjoint(
                    _root(w) for w in re.findall("[a-z]{3,}", step.lower()) if w not in _CONNECTIVES
                )
                for step in steps
            ):
                return True
            # A filename from the report can compete with the requested verb
            # itself. A single shared noun is insufficient.
            if operation:
                verb = _reported_operation(operation, names)
    return bool(compound or verb) and any(
        (compound and len(details.intersection(name)) >= 2) or (verb and name == (verb,))
        for name in others
    )


def _file_match(query: str, candidates: dict[str, str]) -> tuple[str, ...]:
    """A file has to win on both rank and name. Check competing directories too."""
    words = _terms(query)
    first = next(iter(candidates))
    stem = PurePosixPath(first).stem.strip("_")
    if not stem.isalpha() or not _terms(stem):
        return ()
    if not _terms(stem) <= words and not (
        len(stem) >= 4 and any(word.startswith(stem.lower()) for word in words)
    ):
        return ()
    if _incidental_file(query, stem, _parts(candidates[first].rsplit(".", 1)[-1])):
        return ()
    root = set(PurePosixPath(first).parent.parts)
    for other in candidates:
        if other == first:
            continue
        file = PurePosixPath(other)
        if words & _terms(file.stem) or any(
            words & _terms(folder) for folder in set(file.parent.parts) - root
        ):
            return ()
    return (first,)


def preview_opening(row: Mapping[str, Any]) -> list[str] | None:
    """Check the preview wire bounds before printing source. Only LF ends a line."""
    start, end = row.get("start_line"), row.get("end_line")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end < 2**32:
        return None
    body, hint = row.get("body"), row.get("next")
    if row.get("granularity") == "card":
        return [] if row.get("elided") is True and body == "" and hint == "code.read" else None
    if (
        row.get("granularity") != "preview"
        or row.get("elided") is not False
        or not isinstance(hint, str)
        or not re.fullmatch(r"code\.read expected_commit=[0-9a-f]{40}", hint)
        or not isinstance(body, str)
    ):
        return None
    lines = []
    previous = start - 1
    for line in body.removesuffix("\n").split("\n", 3):
        match = re.fullmatch(r"([1-9][0-9]{0,9})\t(.{0,144})", line.removesuffix("\r"))
        if not match or not previous < (number := int(match[1])) <= min(end, start + 2):
            return None
        lines.append(f"{number}  {match[2]}")
        previous = number
    return lines


def _preview_files(rows: list[Any], namespace: str, commit: str) -> dict[str, str]:
    files: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return {}
        path, symbol = row.get("path"), row.get("symbol")
        if (
            row.get("namespace") not in (None, "", namespace)
            or not isinstance(path, str)
            or len(path) > 1024
            or not repository_path(path)
            or not isinstance(symbol, str)
            or path in files
            or not preview_opening(row)
            or row.get("next") != f"code.read expected_commit={commit}"
        ):
            return {}
        files[path] = symbol.replace("::", ".")
    return files


def _ordered_anchors(query: str) -> tuple[str, ...]:
    # Check identifier continuations too. Splitting at a combining mark can
    # turn the suffix of an unrelated name into a requested declaration.
    text = "".join(c if c in ".:" or ("a" + c).isidentifier() else " " for c in query)
    names = (word.strip(".:").replace("::", ".") for word in text.split())
    return tuple(
        dict.fromkeys(
            name
            for name in names
            if all(part.isidentifier() for part in name.split("."))
            and (
                "_" in name
                or "." in name
                or (not name.isupper() and any(c.isupper() for c in name[1:]))
            )
        )
    )


def _anchors(query: str) -> set[str]:
    return set(_ordered_anchors(query))


def _declarations(
    query: str, anchors: set[str], rows: list[Any], files: dict[str, str]
) -> tuple[str, ...]:
    """A bare verb can name both an API function and an implementation method."""
    if query.isidentifier():
        matches = tuple(
            row["path"]
            for row in rows
            if row["path"] in files
            and row.get("kind") in ("function", "method")
            and files[row["path"]].rsplit(".", 1)[-1] == query
        )
        return matches if len(matches) >= 2 else ()
    if len(rows) != 1 or len(anchors) != 1 or looks_named(query):
        return ()
    path, symbol = next(iter(files.items()))
    if rows[0].get("kind") not in ("function", "method", "class", "class_skeleton"):
        return ()
    return (path,) if ("." + symbol).endswith("." + next(iter(anchors))) else ()


def _checked_files(
    namespace: str, preview: Mapping[str, Any], *, test_hits: bool = False
) -> dict[str, str]:
    state = preview.get("as_of")
    rows = preview.get("results")
    if (
        preview.get("retrieval_risk") != "low"
        or preview.get("pick_confidence") == "low"
        or preview.get("degraded")
        or preview.get("note")
        not in (
            None,
            "",
            'Preview omits results. Use bodies="auto" to page the ranking.',
        )
        or not _complete(preview)
        or not isinstance(state, Mapping)
        or state.get("status") != "fresh"
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 3
    ):
        return {}
    commit = state.get("commit")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        return {}
    files = _preview_files(rows, namespace, commit)
    if test_hits and all(_TEST_PATH.search(p) for p in files):
        return files
    return {p: symbol for p, symbol in files.items() if implementation_path(p)}


_WHERE = re.compile(
    r"(?<!\.)(?<!::)\bwhere\s+(?:is|are|was|were|do|does|did|can|could|should|would|will|"
    r"may|might|has|have|to)\b",
    re.IGNORECASE,
)


_COUNTED_LOCATIONS = re.compile(
    # "Which helper can find two files?" asks for the helper. Count an
    # imperative only at a request boundary or when addressed to the reader.
    r"(?:(?<!\.)(?<!::)\b(?:(?:which|what)(?:\s+(?:are|is))?|where\s+(?:are|is))"
    r"|(?:(?:^|[.?!;]\s+)(?:please\s+)?|\b(?:could|can|would)\s+you\s+(?:please\s+)?)"
    r"(?:show|find|locate|list|name|identify)(?:\s+me)?)\s+"
    r"(?:(?:the|those|these|exactly)\s+)?"
    r"(single|one|both|two|three|four|five|[1-9][0-9]*)\s+"
    r"(?:(?:distinct|separate|source|implementation)\s+)?"
    r"(files?|paths?|methods?|functions?|definitions?)\b",
    re.I,
)
_LOCATION_COUNTS = {"single": "1", "one": "1", "both": "2", "two": "2", "three": "3"}


# "Where are both paths normalized?" asks for the normalization site.
_WHERE_TARGET = re.compile(
    r"\s*(?:[.?!]|$|(?:for|that|which|defined|declared|located|implemented)\b)", re.I
)


def _requested_count(query: str) -> tuple[str, str] | None:
    requested = None
    for match in _COUNTED_LOCATIONS.finditer(query):
        if match[0][:5].lower() == "where" and not _WHERE_TARGET.match(query, match.end()):
            continue
        if requested is not None:
            # Separate counts can apply to different parts of the question.
            return None
        number, unit = match[1].lower(), match[2].lower()
        requested = _LOCATION_COUNTS.get(number, number), unit.removesuffix("s")
    return requested


_ONE_LOCATION = re.compile(r"\b(?:single|same|one|1) (?:[\w-]+ ){0,2}(?:files?|paths?)\b", re.I)
_OTHER_INTENT = re.compile(
    r"\b(?:tests?|testing|fixtures?|examples?|docs?|documentation|guides?|tutorials?|manuals?)\b",
    re.I,
)
_OTHER_OWNER = re.compile(
    r"\b(?:(?:callers?|callees?|users?|consumers?) of|references? to|usages? of"
    r"|(?:their|its) (?:callers?|callees?|references|users|uses)"
    r"|(?:who|what|which (?:functions?|methods?|files?|class(?:es)?)) (?:calls?|invokes?|uses?)"
    r"|where (?:are|were) .+ (?:called|invoked|used|referenced|tested))\b",
    re.I,
)


def class_request(text: str) -> bool:
    """Catch a second request, including a passive one in the report."""
    return bool(
        re.search(
            r"\b(?:i|we|should|could|must|shall|ought|require[ds]?|requested|"
            r"necessary|needed|needs|wanted|desired|expected|mandatory|to|"
            r"code|sources?|definitions?|declarations?|implementations?|locations?|requirements?|"
            r"first|second|last|included|shown|listed|provided)\b",
            text,
            re.I,
        )
    )


def class_report(text: str) -> bool:
    """A first-person or passive request can name an additional location."""
    if class_request(text):
        return False
    # Keep digit and underscore checks on the prose, outside identifiers.
    anchors = _ordered_anchors(text)
    masked = re.sub(r"\b\w+\b", lambda m: "Identifier" if m[0] in anchors else m[0], text)
    # Only a pair of names sharing a predicate may form a coordinated
    # subject. A list of separate noun groups could request both files.
    if masked.startswith("Identifier "):
        masked = "The " + masked
    # Require a class subject. "The answer has to contain TicketLog"
    # describes the requested output, even though it mentions a class.
    subject = re.match(r"(?:[Tt]he|[Aa]n?|[Mm]y|[Oo]ur) Identifier ", masked)
    if not subject:
        return False
    rest = re.sub(r"^and (?:the )?Identifier ", "", masked[subject.end() :], count=1)
    shared = masked[: subject.end()] + rest
    if _SEPARATOR.search(shared) or re.search(r"\b(?:then|also|followed)\b|  ", shared, re.I):
        return False
    # Require a predicate. A word ending in "s" can be part of a
    # noun group such as "the TicketLog status fields".
    if shared != masked:
        predicate = re.fullmatch(
            r"(?:classes )?(?:disagree|agree|differ|conflict|match|diverge)", rest
        )
    else:
        # A relative clause can describe a target without reporting a problem.
        predicate = re.match(
            r"(?:(?!(?:that|which|where|whose|who)\b)[a-z]+ |"
            r"class (?:in|under) (?:the )?[a-z]+ (?:module |package )?)?"
            r"(?:(?:disagrees|agrees|conflicts|diverges) with |differs from |"
            r"(?:is|was|has|had) |(?:shows|showed|returns|returned|reports|reported|"
            r"displays|displayed|contains|contained|produces|produced|"
            r"prints|printed|raises|raised|throws|threw) (?:a|an|the|its) )"
            r"[a-zA-Z]",
            rest,
        )
    return bool(predicate) and simple_report(shared)


def _context_only(query: str) -> bool:
    """Named operations can be inputs to a request for another artifact."""
    if len(query) > 256 or len(anchors := _ordered_anchors(query)) < 2:
        return False
    # The report can name the operations or mention other artifacts.
    # When there is an explicit request, use it to determine their role.
    parts = sentences(inline_names(query, anchors))
    # A report can name another class without requesting its file. Never
    # discard a command such as "open TicketLog" as background.
    if (
        len(parts) == 2
        and not parts[0].asked
        and class_report(parts[0].text)
        and (role := class_subject(parts[1].action))
        and not _ordered_anchors(role.action)
    ):
        return True
    questions = [
        part.action
        for part in parts
        if part.asked or _QUESTION_START.match(part.action) or _COMMAND.match(part.action)
    ]
    for part in questions or [query]:
        prose = re.sub(r"\w+(?:(?:\.|::)\w+)+", "@", part)
        if _OTHER_INTENT.search(prose):
            return True
        question = " ".join(part.split())
        # In "find X, the caller of Y and Z" the caller is already named.
        if any(
            not _ordered_anchors(question[: m.start()]) for m in _OTHER_OWNER.finditer(question)
        ):
            return True
    return False


def join_locations(query: str) -> str:
    """Only join requests when the original owner and count constraints hold."""
    candidate = pair_text(query)
    if candidate != query and (
        _context_only(query) or _requested_count(query) != _requested_count(candidate)
    ):
        return query
    return candidate


def source_command(query: str, owners: Collection[str]) -> str:
    return command_text(join_locations(inline_names(query, owners)))


def _locations(query: str, paths: tuple[str, ...], *, same_owner: bool = False) -> tuple[str, ...]:
    """Withhold suggestions that conflict with the number of requested locations."""
    if not paths or (len(paths) > 1 and (_EXCLUSION.search(query) or _context_only(query))):
        return ()
    # Count only requested results. A decoder reading two files is one operation.
    if requested := _requested_count(query):
        expected, unit = requested
        if unit in ("file", "path"):
            if str(len(paths)) != expected:
                return ()
        elif expected != "1" and len(paths) == 1:
            # A filename cannot establish that both declarations are in it.
            return ()
    # Two independently checked operations may lead to the same file.
    # An explicit request for a number of files still takes precedence.
    if same_owner and len(paths) == 1:
        return paths
    # Count question phrases so a SQL keyword or Query.where cannot add a question.
    questions = _WHERE.finditer(query)
    for count, _ in enumerate(questions, start=1):
        if count > len(paths):
            return ()
    return paths


_TS_CONTRACT = re.compile(
    r"\d+\t[ \t]*(?:export[ \t]+(?:default[ \t]+)?)?(?:declare[ \t]+)?"
    r"(?:interface|type)[ \t]+[$A-Za-z_]"
)


def _contract_only(query: str, row: Mapping[str, Any], *, named: bool) -> bool:
    """A filename and a type signature cannot confirm runtime behavior."""
    if (
        not row["path"].endswith((".ts", ".tsx", ".mts", ".cts"))
        or row.get("kind") != "class_skeleton"
        or not _TS_CONTRACT.match(row["body"])
    ):
        return False
    name, implementation = definition_reference(query)
    if name != query:
        return implementation
    # A clause about the implementation can qualify the requested declaration.
    if re.search(r"\b(?:defin(?:e[ds]?|ition)|declar(?:e[ds]?|ation))\b", query, re.I):
        return False
    if re.match(r"(?:which|what) (?:file |class |function )?implements\b", query, re.I):
        return True
    # In "the interface I implemented", the object of the request is still the interface.
    if re.fullmatch(r"where (?:is|are) .*\b(?:interface|type|alias) implemented[.?]?", query, re.I):
        return True
    # An interface can itself be named Implementation.
    leaf = row["symbol"].rsplit("::", 1)[-1]
    if leaf.isidentifier() and re.search(rf"\b{re.escape(leaf)} (?i:implementation)[.?]?$", query):
        return True
    parts = sentences(query)
    return (
        not named
        and bool(parts)
        and not any(part.asked for part in parts[:-1])
        and bool(re.match(r"(?:where|how|why) (?:do|does|did)\b", parts[-1].action, re.I))
        and not re.search(r"\b(?:interface|type|alias)\b", query, re.I)
        and not (leaf.isidentifier() and re.search(rf"\b{re.escape(leaf)}\b", query))
    )


def _missing_action(query: str, stem: str, names: set[str] | frozenset[str]) -> bool:
    if not (actions := coordinated_actions(query, report=True)):
        return False
    evidence = names | _parts(stem)
    left, right = (_parts(step) - _CONNECTIVES for step in actions)
    return evidence.isdisjoint(left - right) or evidence.isdisjoint(right - left)


def _preview_conflict(
    query: str,
    rows: list[Any],
    files: dict[str, str],
    path: str,
    *,
    prose: bool = False,
    named: bool = False,
) -> bool:
    stem = PurePosixPath(path).stem.strip("_").lower()
    names = _parts(files[path].rsplit(".", 1)[-1])
    first = next(row for row in rows if row["path"] == path)
    if first["symbol"].count("::") > 1 and (declaration := _function_names(first, competing=True)):
        names.update(_parts(declaration[0]))
    if _missing_action(query, stem, names):
        return True
    if named:
        return False
    # A prose match can come from the owner alone. Check it as a
    # filename only if the report actually names that file.
    if prose:
        parts = sentences(query)
        if len(parts) != 2 or not _mentions_stem(parts[0].text, stem):
            return False
    rivals = (
        _spelling(pair[1], all_words=True)
        for row in rows
        if row["path"] in files
        and row["path"] != path
        and (pair := _function_names(row, competing=True))
    )
    return _competing_declaration(query, stem, names, rivals)


_ADDED_WRAPPERS = r"(?:i|we) (?:added|installed|registered|supplied|attached|configured)"


def needs_wrapper_order(query: str, paths: Iterable[str]) -> bool:
    """Neither a matching name nor a preview can establish how the wrappers nest."""
    return (
        len(query) <= 256
        and re.match(_ADDED_WRAPPERS + " ", query, re.I) is not None
        and len(re.findall(r"\bwhere\b", query, re.I)) == 2
        and re.search(r"\b(?:wrap|chain|decorate|nesting|wrapping|composition)\b", query, re.I)
        is not None
        and re.search(r"\b(?:first|last)\b", query, re.I) is not None
        and re.search(r"\b(?:outermost|innermost|outside|inside)\b", query, re.I) is not None
        and any(p.endswith((".ts", ".tsx", ".mts", ".cts")) for p in paths)
    )


_OUTPUT_UNIT = r"(?:log|record|output|event|message)"
_FIELD_OUTPUT = re.compile(rf"\b(?P<format>[a-z]+) (?P<unit>{_OUTPUT_UNIT})s?\b")
_CUSTOM_FIELD = r"(?:custom|extra|user|user-provided|supplied|provided|existing|original)"
_STANDARD_FIELD = r"(?:built[- ]in|standard|reserved|default|actual)"
_FIELD_CONFLICT = r"(?:collides|clashes|conflicts)"
_FIELD_MOVE = re.compile(
    rf"where (?:are (?:the )?(?:collisions|clashes|conflicts) with (?:the )?{_STANDARD_FIELD} "
    rf"([a-z]+)(?: field)?|is (?:the )?{_CUSTOM_FIELD} (?:([a-z]+) )?(?:field|value)) "
    r"(?:renamed|moved(?: aside)?|prefixed|relocated)"
)


def needs_field_transfer(query: str, paths: Iterable[str]) -> bool:
    """Two locations for a collision need the same key, even when names match."""
    text = " ".join(query.lower().split())
    return bool(
        len(text) <= 256
        and "field" in text
        and _FIELD_OUTPUT.search(text)
        and len(re.findall(r"\bwhere\b", text)) == 2
        and (_FIELD_MOVE.search(text) or re.search(rf"\b{_FIELD_CONFLICT}\b", text))
        and any(path.endswith(".go") for path in paths)
    )


def _choices(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...] | None:
    if needs_wrapper_order(query, files) or needs_field_transfer(query, files):
        return None
    anchors = _anchors(query)
    chosen = _declarations(query, anchors, rows, files)
    if not chosen:
        chosen = _named_files(anchors, files) if anchors else _file_match(query, files)
    if len(chosen) == 1 and not _supports_question(query, rows, chosen[0]):
        # Rejecting an incomplete answer cannot corroborate a lower ranked file.
        return None
    if any(r["path"] in chosen and r.get("via") != "both" for r in rows):
        return ()
    if len(chosen) == 1 and _preview_conflict(query, rows, files, chosen[0], named=bool(anchors)):
        # Falling through to prose matching could promote either side of the conflict.
        return None
    if len(chosen) == 1:
        row = next(r for r in rows if r["path"] == chosen[0])
        if _contract_only(query, row, named=bool(anchors)):
            # A different function may just repeat the nouns in the question.
            # Leave the full preview for the caller to inspect.
            return None
    return _locations(query, chosen)


def _root(word: str) -> str:
    """Match a plural or gerund to the spelling in a declaration."""
    word = word.lower()
    # A final double s belongs to the name. Its plural adds the whole "es".
    if word.endswith("sses"):
        word = word[:-2]
    elif not word.endswith("ss"):
        word = word.removesuffix("s")
    if len(word) > 6 and word.endswith("ing"):
        return word[:-3]
    return word.removesuffix("e") if len(word) > 4 else word


def _python_names(row: Mapping[str, Any]) -> tuple[str, str] | None:
    if not row["path"].endswith(".py") or row.get("kind") not in (
        "function",
        "method",
        "class",
        "class_skeleton",
    ):
        return None
    parts = row["symbol"].split("::")
    leaf = parts[-1]
    if not leaf.isascii() or not leaf.isidentifier():
        return None
    lines = (line.partition("\t")[2] for line in row["body"].split("\n"))
    source = next((line for line in lines if not line.lstrip().startswith("@")), "")
    owner = parts[-2] if len(parts) > 2 else ""
    if len(leaf) > len(source) or bool(owner) != source.startswith((" ", "\t")):
        return None
    if row["kind"].startswith("class"):
        pattern = rf"class {leaf}[ \t]*[(:]"
    else:
        pattern = rf"(?:async )?def {leaf}[ \t]*\("
    return (owner, leaf) if re.match(pattern, source.lstrip()) else None


def _python_method_owner(row: Mapping[str, Any]) -> str:
    """Read a checked symbol even when the preview omits its long signature."""
    if not row["path"].endswith(".py") or not implementation_path(row["path"]):
        return ""
    symbol: str = row["symbol"]
    parts = symbol.rsplit("::", 2)
    if len(parts) != 3:
        return ""
    # Nested classes have the same number of symbol parts. Their header
    # can be omitted too. Only a visible method opening contradicts the kind.
    if row.get("kind") in ("class", "class_skeleton") and not _python_names(
        {**row, "kind": "method"}
    ):
        return ""
    return parts[1]


def _python_body(lines: list[str]) -> list[ast.stmt] | None:
    """Check the function's own statements after an optional docstring."""
    try:
        nodes = ast.parse(dedent("\n".join(lines))).body
    except (SyntaxError, ValueError, RecursionError):
        # A three-line preview can end inside a signature or expression.
        return None
    if len(nodes) != 1 or not isinstance(nodes[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    function = nodes[0]
    return function.body[1:] if ast.get_docstring(function) is not None else function.body


def _python_stub(body: list[ast.stmt], *, complete: bool) -> bool:
    if not body:
        return complete
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Raise):
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        if isinstance(exc, ast.Name):
            return exc.id == "NotImplementedError"
        return (
            isinstance(exc, ast.Attribute)
            and exc.attr == "NotImplementedError"
            and isinstance(exc.value, ast.Name)
            and exc.value.id == "builtins"
        )
    return isinstance(stmt, ast.Pass) or (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


# Only a simple signature with a visible body. A Go prototype can also be a
# function chunk, and the brace of an anonymous return type starts no body.
_GO_SIGNATURE = r"([A-Za-z_]\w*)[ \t]*\([\w \t,.*\[\]]*\)[ \t]*"
_GO_TYPE = r"(?:\[\]|\*)?(?!(?:interface|struct)\b)[A-Za-z_]\w*(?:\.\w+)?"
_GO_FUNCTION = re.compile(r"func[ \t]+" + _GO_SIGNATURE + rf"(?:{_GO_TYPE}[ \t]*)?\{{", re.ASCII)
_GO_METHOD = re.compile(
    r"func[ \t]+\((?:[A-Za-z_]\w*[ \t]+)?\*?([A-Za-z_]\w*)\)[ \t]+"
    + _GO_SIGNATURE
    + rf"(?:(?:{_GO_TYPE}|\([\w \t,.*\[\]]+\))[ \t]*)?\{{",
    re.ASCII,
)
_TS_FUNCTION = re.compile(
    r"(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function[ \t]+"
    r"([A-Za-z_]\w*)[ \t]*\([\w \t,.?:<>\[\]]*\)[ \t]*"
    r"(?::[ \t]*(?!(?:keyof|readonly)\b)[\w.]+(?:<[\w.]+>)?(?:\[\])?[ \t]*)?\{",
    re.ASCII,
)


def _function_names(row: Mapping[str, Any], *, competing: bool = False) -> tuple[str, str] | None:
    """Match the owner and function against the source opening."""
    if row.get("kind") not in ("function", "method"):
        return None
    path = row["path"]
    scope, _, leaf = row["symbol"].partition("::")
    number, _, source = row["body"].partition("\n")[0].partition("\t")
    if number != str(row["start_line"]):
        return None  # The preview can omit a long first line.
    if path.endswith(".py"):
        if scope != path[:-3].replace("/", ".") or any(
            not name.isidentifier() or iskeyword(name) for name in leaf.split("::")
        ):
            return None
        lines = [line.partition("\t")[2] for line in row["body"].removesuffix("\n").split("\n")]
        complete = len(lines) == row["end_line"] - row["start_line"] + 1
        while lines and lines[0].lstrip().startswith("@"):
            if re.match(
                r"@[ \t]*(?:\w+\.)*(?:overload|abstractmethod|abstractproperty)\b",
                lines.pop(0).lstrip(),
            ):
                return None
        # A visible function name can challenge a filename even when
        # the preview cuts off the parameters or the body is inline.
        if not lines or (not competing and not lines[0].rstrip().endswith(":")):
            return None
        body = _python_body(lines)
        if body is not None and _python_stub(body, complete=complete):
            return None
        return _python_names(row)
    if path.endswith(".go"):
        directory, _, package = scope.rpartition(".")
        if (
            directory != (path.rpartition("/")[0].replace("/", ".") or "/")
            or not package.isidentifier()
        ):
            return None
        if method := _GO_METHOD.match(source):
            return (method[1], method[2]) if leaf == f"{method[1]}::{method[2]}" else None
        match = _GO_FUNCTION.match(source)
    elif path.endswith((".ts", ".tsx", ".mts", ".cts")):
        if scope != path.rsplit(".", 1)[0].replace("/", "."):
            return None
        match = _TS_FUNCTION.match(source)
    else:
        return None
    return ("", match[1]) if row["kind"] == "function" and match and match[1] == leaf else None


def _spelling(name: str, *, all_words: bool = False) -> tuple[str, ...]:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    pattern = r"[A-Za-z]+" if all_words else r"[A-Za-z]{3,}"
    return tuple(_root(word) for word in re.findall(pattern, words))


def _parts(name: str) -> set[str]:
    return set(_spelling(name))


def _dependencies(
    anchors: set[str], words: list[str], names: dict[str, tuple[str, str]], files: dict[str, str]
) -> tuple[str, ...]:
    """Keep both ends of a named dependency, even if one uses prose."""
    if len(names) != 2 or not all(
        sum(f".{anchor}." in f".{files[p]}." for p in names) == 1 for anchor in anchors
    ):
        return ()
    terms = {_root(w) for w in words}
    pairs = {a.lower() + b.lower() for a, b in zip(words, words[1:], strict=False)}
    for owner, leaf in names.values():
        if not any(
            name in anchors
            or name.lower() in pairs
            or (len(parts := _parts(name)) >= 2 and parts <= terms)
            for name in (owner, leaf)
        ):
            return ()
    return tuple(names)


def _independent_name(query: str, row: Mapping[str, Any], leaf: str, terms: set[str]) -> bool:
    """A lower-ranked declaration needs more than its module name in prose."""
    # A two-word topic may spell one identifier with no camel-case break.
    if joined := re.fullmatch(r"([A-Za-z]+)[\s-]+([A-Za-z]+)[?.!]?", query.strip()):
        if leaf.strip("_").lower() == (joined[1] + joined[2]).lower().removesuffix("s"):
            return True
    stem = _root(PurePosixPath(row["path"]).stem.strip("_"))
    member = terms & _parts(leaf)
    if stem in terms:
        return bool(member - {stem}) or bool(re.search(rf"\b{re.escape(leaf)}\b", query))
    if row["kind"] not in ("class", "class_skeleton"):
        return True
    # A class header has no action to corroborate a loose match. Check
    # consecutive words in the query as well as in the type name.
    name = _spelling(leaf, all_words=True)
    for phrase in re.split(r"[^\s\w-]+", query):
        words = tuple(_root(word) for word in re.findall(r"\w+", phrase))
        if any(words[i : i + len(name)] == name for i in range(len(words) - len(name) + 1)):
            return True
    return False


def _prose_files(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    words = re.findall(r"\b[A-Za-z]{3,}\b", query)
    names = {r["path"]: pair for r in rows if r["path"] in files and (pair := _python_names(r))}
    if anchors := _anchors(query):
        return _dependencies(anchors, words, names, files) if len(rows) == 2 else ()
    if len(words) < 2:
        return ()
    terms = {_root(word) for word in words}
    if not any(path.endswith(".py") for path in files):
        # A file stem repeating one word of the function adds no evidence.
        names = {
            row["path"]: pair
            for row in rows
            if row["path"] in files
            and (pair := _function_names(row))
            and not pair[0]
            and len(terms & _parts(pair[1])) >= 2
        }
    capitals = {_root(w) for w in words if w.isupper()}
    explicit = []
    matches = []
    for path, (owner, leaf) in names.items():
        module = PurePosixPath(path).stem.strip("_")
        member = terms & _parts(leaf)
        scope = terms & _parts(owner)
        # Repeating that filename in a class or function adds no evidence.
        if scope | member == {_root(module)} and _incidental_file(query, module):
            continue
        # Exact case can disambiguate two files that share a common noun.
        if owner in words and owner[:1].isupper():
            if path != rows[0]["path"]:
                return ()
            explicit.append(path)
        elif capitals & scope and len(scope | member) > 1:
            explicit.append(path)
        if (
            (
                len(words) == 2
                and leaf.lower().strip("_") == "".join(words).lower().removesuffix("s")
            )
            or (_root(module) in terms and member)
            or (not owner and len({t for t in member if len(t) > 4}) >= 2)
            or (scope & member and (path == rows[0]["path"] or _root(owner) in member))
        ):
            matches.append(path)
    if explicit:
        return tuple(explicit) if len(explicit) == 1 else ()
    if len(matches) != 1:
        return ()
    path = matches[0]
    owner, leaf = names[path]
    # Apply the veto after checking for rivals. Rejecting a weak match
    # must not promote another candidate.
    if not owner and path != rows[0]["path"]:
        row = next(r for r in rows if r["path"] == path)
        if not _independent_name(query, row, leaf, terms):
            return ()
    return (path,)


def _specific_module(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    # A compound module name and its opening can corroborate a more specific topic.
    phrase = re.match(r"([A-Za-z]{3,}) ([A-Za-z]{3,})\b", query)
    if not phrase:
        return ()
    for row in rows:
        path = row["path"]
        if (
            path in files
            and path.endswith(".py")
            and row.get("lexical_rank") == 1
            and _root(PurePosixPath(path).stem.strip("_")) == phrase[1].lower() + _root(phrase[2])
            and phrase[0].lower() in row["body"].lower()
        ):
            return (path,)
    return ()


def _tested_function(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    """A test can corroborate a topic when it crowds out other implementations."""
    if len(files) != 1 or len(rows) != 3 or _anchors(query):
        return ()
    tokens = re.findall("[a-zA-Z]+", query)
    if any(c in query for c in "`()") or any(word != "I" and word.istitle() for word in tokens[1:]):
        return ()
    words = {word.lower() for word in tokens}
    singular = {word.removesuffix("es" if word.endswith("sses") else "s") for word in words}
    if (
        (words | singular) & (TEST_WORDS | DOC_WORDS)
        or {"from", "to"} <= words
        or "?" in query[:-1]
    ):
        return ()
    if re.search(
        r"\b(?:and|or|both|between|across|through|trace|follow|files|calls?|callers?"
        r"|examples?|specs?|(?:re|unit|doc)?test\w*|document\w*|docstring\w*)\b",
        query,
        re.I,
    ):
        return ()
    path = next(iter(files))
    tests = [row for row in rows if row["path"] != path]
    suffix = PurePosixPath(path).suffix
    extensions = (
        (suffix,)
        if suffix in (".py", ".go")
        else (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
    )
    if any(len(r["symbol"]) > 2048 for r in rows) or any(
        not r["path"].endswith(extensions) or not _TEST_PATH.search(r["path"]) for r in tests
    ):
        return ()
    source = next(row for row in rows if row["path"] == path)
    names = _function_names(source)
    if not names:
        return ()
    terms = {_root(word) for word in words - _QUESTION_WORDS}
    topics = {t for t in terms if len(t) >= 4} & _parts(" ".join(names)) & _parts(source["body"])
    for test in tests:
        caption = _parts(test["symbol"].split("::")[-1]) & _parts(test["body"])
        filename = _parts(PurePosixPath(test["path"]).stem)
        if test.get("via") == "both" and topics & (filename | caption):
            return (path,)
    return ()


def _answers_member(query: str, row: Mapping[str, Any]) -> bool:
    """Only an exact, explicitly scoped question can rely on this single hit."""
    name, implementation = definition_reference(query)
    if name == query or (
        "::" not in name and ("." not in name or (name.islower() and "()" not in query))
    ):
        return False
    scoped = name if "::" in name else name.replace(".", "::")
    symbol = row["symbol"]
    if not ("::" + symbol).endswith("::" + scoped):
        return False
    if not implementation:
        return True
    # A signature on a type can have exactly the requested name. The exact
    # implementation route answers only for a nested script function.
    path = row["path"]
    if (
        row.get("tier") != "treesitter"
        or symbol.count("::") < 2
        or not script_source(path)
        or symbol.partition("::")[0] != path.rsplit(".", 1)[0].replace("/", ".")
    ):
        return False
    label, _, opening = row["body"].partition("\t")
    # A clipped opening can end in a parameter list. A complete
    # declaration must show a body.
    complete = (
        len(opening.removesuffix("\n").split("\n")) == row["end_line"] - row["start_line"] + 1
    )
    if complete and ("{" not in opening or "}" not in opening):
        return False
    leaf = re.escape(scoped.rsplit("::", 1)[-1])
    return label == str(row["start_line"]) and bool(
        re.match(
            rf"^[ \t]*(?:async[ \t]+)?function(?:[ \t]+|[ \t]*\*[ \t]*){leaf}[ \t]*(?=[(<])",
            opening,
        )
    )


def _exact_owner(
    query: str, namespace: str, preview: Mapping[str, Any], files: dict[str, str]
) -> tuple[str, ...]:
    """One exact declaration in a complete preview can stand without a second lookup."""
    rows = preview["results"]
    work = preview.get("retrieval_work", {})
    if (
        preview.get("namespace") not in (None, "", namespace)
        or preview.get("coverage")
        or preview.get("note")
        or preview.get("next_cursor")
        or preview.get("has_more")
        or preview.get("cut") is not None
        or preview.get("ignored_args")
        or preview.get("set_changed")
        or preview.get("ambiguous")
        or preview.get("resolved_by")
        or preview.get("namespaces_unread_count")
        or preview["as_of"]["commit"] == "0" * 40
        or preview.get("not_covered")
        or not isinstance(work, Mapping)
        or work.get("preview_omitted")
        or len(rows) != 1
        or rows[0].get("via") != "symbol"
        or rows[0].get("kind") != "symbol"
    ):
        return ()
    row = rows[0]
    if _is_package_reference(query):
        return tuple(files) if row["symbol"] == query else ()
    return tuple(files) if _answers_member(query, row) else ()


def shortlist(query: str, namespace: str, preview: Mapping[str, Any]) -> tuple[str, ...]:
    """Suggest implementation files for triage. The caller keeps the full preview."""
    files = _checked_files(namespace, preview)
    if not files or (registration_order(query) and len(_ordered_anchors(query)) >= 2):
        return ()
    choices = _suggest(query, namespace, preview, files)
    if len(choices) == 1 and len(files) > 1 and (roles := class_roles(query)):
        # A matching filename cannot hide another requested owner.
        for row in preview["results"]:
            if (
                row["path"] not in files
                or row["path"] == choices[0]
                or not row["path"].endswith(".py")
            ):
                continue
            owner = _python_method_owner(row)
            if not owner and row.get("kind") in ("class", "class_skeleton"):
                owner = row["symbol"].rsplit("::", 1)[-1]
            if any(role.name == owner for role in roles):
                return ()
    return choices


def _suggest(
    query: str, namespace: str, preview: Mapping[str, Any], files: dict[str, str]
) -> tuple[str, ...]:
    if (
        preview.get("route") == "symbol_exact"
        and query.isascii()
        and len(query) <= 256
        and (_is_package_reference(query) or _DEFINITION_QUESTION.fullmatch(query))
    ):
        return _exact_owner(query, namespace, preview, files)
    rows = preview["results"]
    choices = _choices(query, rows, files)
    if choices is None or names_annotation(query, choices):
        return ()
    if not query.isascii() or len(query) > 256:
        return choices
    if query.isidentifier():
        candidates = [
            r for r in rows if r["path"] in files and r["symbol"].split("::")[-1] == query
        ]
        if any(r.get("via") != "both" or not _python_names(r) for r in candidates):
            return choices
        modules = [r["path"] for r in candidates if r["symbol"].count("::") == 1]
        return tuple(modules) if len(modules) == 1 else choices
    if choices:
        if len(choices) != 1 or _anchors(query):
            return choices
        proposed = _specific_module(query, rows, files)
    else:
        proposed = _prose_files(query, rows, files) or _tested_function(query, rows, files)
    if len(proposed) == 1 and (
        not _supports_question(query, rows, proposed[0])
        or _preview_conflict(query, rows, files, proposed[0], prose=True)
    ):
        return ()
    if any(r["path"] in proposed and r.get("via") != "both" for r in rows):
        return choices
    return () if names_annotation(query, proposed) else _locations(query, proposed or choices)


def _first_file(
    topic: str, rows: list[Any], files: dict[str, str], choices: tuple[str, ...]
) -> str | None:
    if len(files) == 1 and len(choices) == 1:
        return choices[0]
    if not topic.isidentifier():
        return None
    # Match the module declaration itself, including case and indentation.
    name = re.escape(topic)
    declaration = re.compile(rf"[0-9]+\t(?:(?:async )?def {name}[ \t]*\(|class {name}[ \t]*[(:])")
    if not any(row["symbol"] for row in rows):
        # A blank anonymous opening has no source that can distinguish the files.
        if any(line.partition("\t")[2].strip() for r in rows for line in r["body"].split("\n")):
            return None
        matches = [r for r in rows if r.get("via") != "vector"]
    else:
        matches = [
            r
            for r in rows
            if r["path"].endswith(".py")
            and r.get("kind") in ("function", "class", "class_skeleton")
            and files.get(r["path"], "").rsplit(".", 1)[-1] == topic
            and declaration.match(r["body"])
        ]
    if len(matches) == 1 and matches[0].get("via") == "both" and matches[0]["path"] in files:
        return str(matches[0]["path"])
    return None


def tool_files(
    topic: str, namespace: str, preview: Mapping[str, Any]
) -> tuple[str | None, tuple[str, ...]]:
    """Choose display order and hints from the same verified server ranking."""
    files = _checked_files(namespace, preview)
    if not files:
        return None, ()
    rows = preview["results"]
    choices = _choices(topic, rows, files)
    if choices is None:
        return None, ()
    first = _first_file(topic, rows, files, choices)
    return first, choices if not first or first in choices else ()
