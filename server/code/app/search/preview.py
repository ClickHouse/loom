"""A first-page file preview. Only the indexed blob can supply physical source lines."""

from __future__ import annotations

import asyncio
import re
from io import StringIO

from starlette.exceptions import HTTPException

from server.code.api.models_common import _safe_path
from server.code.api.models_read import CodeReadRange
from server.code.app import read
from server.code.app.index.denylist import under_prefixes
from server.code.app.search.preview_delegation import (
    MAX_BODY_CHARS,
    checked_chunks,
    delegate_slot,
    plain_preview,
    preview_prose,
)
from server.code.app.search.priors import _QUERY_STOPWORDS, is_generated_file, is_prose_path
from server.code.app.search.shape import is_code_word
from server.code.app.search.state import CodeSearchResult, PreviewPair, _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.deadline import Budget
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index.question_kind import mentions_incident
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.test_conventions import TEST_PAYLOAD_PATH_PATTERN, is_test_unit_path
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from server.code.store.index import CodeRepo, is_noise_path
from server.code.store.index import is_test_path as is_index_test_path
from server.core import ch
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations

_MAX_PATHS = 5  # not a setting: the file count in the paths contract
_MAX_FILES = 3  # not a setting: fixed preview bounds in the wire contract
_MAX_LINES = 3  # not a setting: fixed preview bounds in the wire contract
_LINE_CHARS = 144
_MAX_SECONDS = 0.5  # not a setting: the optional verification's share of one search
_PAGE_RESERVE_MS = 50  # not a setting: leave time for the freshness check
_MAX_BYTES = 2_000_000  # not a setting: all three blob reads share this bound

_WHERE = re.compile(r"\bwhere\s+(?:is|are|does|do)\b", re.I)
# A brief statement of the goal can precede a single positive request.
_TRACE = re.compile(
    r"(?:(?:[\w-]+ ){1,4}(?:needs?|requires?|wants?|should|must) [\w -]+\. )?"
    r"(?:please )?(?:trace|follow) (\w+) from [\w -]+? "
    r"(?:through|via) [\w -]+? to [\w -]+[.?]?",
    re.I,
)
# Both retrieval legs can match a stage the caller explicitly ruled out.
_TRACE_EXCLUSION = re.compile(
    r"\b(?:no|not|never|without|except|avoid(?:ing)?|skip(?:ping)?|omit(?:ting)?|"
    r"(?:ignor|exclud)(?:e|ing)|"
    r"and|or|then|why|what|how|where|which|who|leave|leaving|left|"
    r"but|instead|versus|vs|(?:rather|other)\s+than)\b|n['’]t\b",
    re.I,
)
# Test runners can use any source extension. Also protect mirrored test modules.
_TEST_SUPPORT = re.compile(
    r"(?:^|/)(?:e2e|cypress|__tests__|(?:[^/]+[_-])?(?:tests?|specs?))(?:/|\.[^/]+$)", re.I
)
_OTHER_INTENT = re.compile(
    r"\b(?:specs?|examples?|cases?|suites?|fixtures?|assertions?|mocks?|coverage|"
    r"jest|vitest|mocha|junit|rspec|cypress|playwright|e2e|end[- ]to[- ]end|"
    r"(?:re|unit|doc|py|g)?test\w*|"
    r"docs?|document\w*|docstring\w*|guides?|tutorials?|manuals?|readmes?|changelogs?)\b",
    re.I,
)
_EXCLUSION_OR_EXERCISE = re.compile(
    r"\b(?:neither|nor|unless|skips|ignores|excludes|avoids|omits|verify|verifies|asserts?|"
    r"exercises?|fakes?|stubs?|simulates?|validates?|expects?|covers?|reproduces?)\b",
    re.I,
)


def _two_operations(query: str) -> bool:
    """Only two distinct questions can displace a second test beside an implementation."""
    if len(query) > 512 or not re.fullmatch(r"[A-Za-z][A-Za-z ,?.-]*\?", query):
        return False
    query = " ".join(query.split())
    report, _, request = query.rpartition(". ")
    if (
        "?" in report
        or any(_TRACE_EXCLUSION.search(part) for part in re.split(r"\band\b", report, flags=re.I))
        or re.search(
            r"(?:^|\. )(?:only|show|list|focus|search|consider|include|look|use|find|"
            r"scan|keep|select|read|inspect|check|give|return|pick|prefer)\b|"
            r"\b(?:please|want|need|prefer|care|interested|asking|looking)\b|"
            # Allow an observed effect. Treat other uses of 'only' as restrictions.
            r"\bonly\b(?! (?:causes?|triggers?|increases?|decreases?|produces?|raises?)\b)",
            report,
            re.I,
        )
        or re.search(r"\bonly\b", request, re.I)
        or _EXCLUSION_OR_EXERCISE.search(query)
        or re.search(
            r"\b(?:verif(?:ied|ying)|(?:assert|exercis|fak|stubb|mock|simulat|validat|expect|"
            r"cover|reproduc|check|skipp|ignor|exclud|avoid|omitt)(?:ed|ing))\b",
            query,
            re.I,
        )
        or re.search(
            r"\b(?:files?|paths?|folders?|director(?:y|ies)|locations?|lines?|scope|"
            r"limit(?:ed)?|restrict(?:ed)?|just|solely|either|cannot)\b",
            query,
            re.I,
        )
    ):
        return False
    asks = re.split(r",? and |\? ", request[:-1], flags=re.I)
    if len(asks) != 2:
        return False
    subjects = []
    for ask in asks:
        match = re.fullmatch(
            r"(?:why|how|where) (?:do|does|is|are) ([a-z]+(?: [a-z]+)+)", ask, re.I
        )
        if not match or _TRACE_EXCLUSION.search(match[1]):
            return False
        subjects.append(set(code_tokens(match[1])) - _QUERY_STOPWORDS)
    left, right = subjects
    return bool(left - right and right - left)


def _location_questions(query: str, *, allow_operations: bool) -> int:
    """Count locations without treating alternatives as two requests."""
    # An explicit path can have an extension the file detector does not recognize.
    if re.search(r"[\n\r/\\]|\.\w", query) or _OTHER_INTENT.search(query):
        return 0
    if allow_operations and _two_operations(query):
        return 2
    parts = _WHERE.split(query)
    if len(parts) == 2:
        return 1
    if len(parts) == 3 and parts[1].rstrip().lower().endswith((" and", "?")):
        return 2
    return 0


def _file_pair(query: str, model: str) -> PreviewPair | None:
    """Keep the two subjects separate when a question asks for two files."""
    if (
        len(query) > 512
        or not re.fullmatch(r"[A-Za-z ,.-]+\??", query)
        or re.search(r"\.\w|\b(?:only|prevents|cancels|blocks|stops|checks?)\b", query, re.I)
        or _EXCLUSION_OR_EXERCISE.search(query)
        or _OTHER_INTENT.search(query)
        or mentions_incident(query)
    ):
        return None
    parts = re.split(r"\band\s+which\s+", query, flags=re.I)
    if len(parts) != 2 or not (first := re.search(r"\bwhich\s+file\s+", parts[0], re.I)):
        return None
    # An exercise, an expected outcome or a condition on the first action
    # can make the test itself one of the files the caller wants.
    request = parts[0][first.end() :].strip()
    if not re.fullmatch(
        r"[a-z]{3,}s (?:an? |the |its )?[a-z]+(?: as (?:an? |the )?[a-z]+)?", request, re.I
    ):
        return None
    parts[0] = parts[0][: first.start()] + " " + request
    if any(_TRACE_EXCLUSION.search(part) for part in parts):
        return None
    # A shared noun alone cannot distinguish saveReceipt from deleteReceipt.
    second = parts[1].rstrip("?").lower()
    if match := re.fullmatch(
        r"(?:file )?(?!implements |class )([a-z]{3,})s (?:an? |the |its )([a-z]{4,})", second
    ):
        action, operand = match.groups()
        modifier = detail = ""
    elif match := re.fullmatch(
        r"(?:file )?implements (?:an? |the )?([a-z]{4,}) of (?:an? |the |its )"
        r"(?:([a-z]+) )?([a-z]{4,})(?:, including (?:the )?([a-z ]+))?",
        second,
    ):
        action, modifier, operand, detail = match.groups("")
    else:
        return None
    left, right = (frozenset(re.findall(r"\b[a-z]{4,}\b", part.lower())) for part in parts)
    if not left.isdisjoint({action, operand}):
        return None
    return PreviewPair(left - right, action, operand, modifier, frozenset(detail.split()), model)


def set_preview_intent(
    st: _SearchState,
    query: str,
    report: str,
    extra_terms: list[str] | None,
    kind_prior: str | None,
    connectivity: str,
    head: CodeUnit | None,
) -> None:
    # Long location questions can take the issue route. Only hybrid questions
    # can use a wrapper's body to find its implementation.
    locations = 0
    pair = None
    if not (report or extra_terms or kind_prior) and connectivity == "off":
        locations = _location_questions(
            query, allow_operations=st.result.retrieval_risk == "low" and not st.result.page_offset
        )
        if st.result.retrieval_risk == "low":
            pair = _file_pair(query, st.model)
        if head and _named_trace(st, query, head):
            st.result.preview_trace = head
    if st.shape == "hybrid" or locations or pair:
        terms = plain_preview(st, query, report)
        st.result.preview_terms = terms if st.shape == "hybrid" else frozenset()
        st.result.preview_locations = locations if terms else 0
        st.result.preview_pair = pair if terms else None


def preview_source_path(path: str) -> bool:
    """A file eligible for promotion as implementation evidence in a preview."""
    return not (
        is_test_path(path)
        or is_test_unit_path(path)
        or is_index_test_path(path)
        or _TEST_SUPPORT.search(path)
        or re.search(TEST_PAYLOAD_PATH_PATTERN, path)
        or is_noise_path(path)
        or is_prose_path(path)
        or path.endswith((".d.cts", ".d.mts"))
        or is_generated_file(path)
    )


def _source_function(unit: CodeUnit) -> bool:
    return unit.kind == "function" and unit.via == "both" and preview_source_path(unit.path)


def _named_trace(st: _SearchState, query: str, head: CodeUnit) -> bool:
    """Only keep a trace whose single named definition leads the fused ranking."""
    if (
        len(st.definition_rows) != 1
        or st.result.retrieval_risk != "low"
        or len(query) > 512
        or not (match := _TRACE.fullmatch(query))
        or not is_code_word(match[1])
        or re.search(r"[\n\r/\\]|\.\w", query)
        or _OTHER_INTENT.search(query)
        or _TRACE_EXCLUSION.search(query)
        or mentions_incident(query)
        or not _source_function(head)
        or bare_name(head.symbol) != match[1]
    ):
        return False
    row = st.definition_rows[0]
    prose = query[: match.start(1)] + query[match.end(1) :]
    return (
        bool(head.unit_id)
        and str(row.get("chunk_id") or "") == head.unit_id
        and row.get("path") == head.path
        and row.get("scope") == head.symbol
        and row.get("kind") == head.kind
        and row.get("start_line") == head.start_line
        and row.get("end_line") == head.end_line
        and bool(preview_prose(st, prose, ""))
    )


def _trace_swap(
    files: list[CodeUnit], other: CodeUnit, units: list[CodeUnit]
) -> list[tuple[int, CodeUnit]]:
    """Only a test mirroring the named implementation can yield its place in the trace."""
    head = files[0]
    name = bare_name(head.symbol)
    stem, _, ext = head.path.rpartition(".")
    directory, slash, base = stem.rpartition("/")
    mirrors = {f"{stem}_test.{ext}", f"{directory}{slash}test_{base}.{ext}"}
    tests = [i for i, u in enumerate(files) if is_test_path(u.path)]
    if len(tests) != 1 or sum(bare_name(u.symbol) == name for u in units) != 1:
        return []
    slot = tests[0]
    test = files[slot]
    if (
        test.path not in mirrors
        or test.kind != "function"
        or test.via != "both"
        or bare_name(test.symbol) not in {"Test" + name, "test_" + name}
        or other.via != "both"
    ):
        return []
    # An unnamed preamble alone says nothing about the next implementation.
    if other.kind == "other" and not other.symbol:
        pos = units.index(other) + 1
        if pos >= len(units) or units[pos].path != other.path:
            return []
        other = units[pos]
    for u in (*files, other):
        if u is test:
            continue
        if (
            not bare_name(u.symbol).isidentifier()
            or not 1 <= u.start_line <= u.end_line < 2**32
            or not _source_function(u)
            or u.path.rpartition("/")[0] != directory
            or not u.path.endswith("." + ext)
        ):
            return []
    return [(slot, other)]


def _go_function(unit: CodeUnit) -> tuple[str, str]:
    """Keep explanatory words separate from the statements that prove a call."""
    if not unit.path.endswith(".go") or len(unit.body) > MAX_BODY_CHARS:
        return "", ""
    # The index can prepend prose and examples. Inspect only the physical lines.
    span = unit.end_line - unit.start_line + 1
    if span <= 0:
        return "", ""
    body = "\n".join(unit.body.removesuffix("\n").split("\n")[-span:])
    code = "\n".join(line.partition("//")[0] for line in body.split("\n")).strip()
    # Accept only simple bodies. A string or block comment could hide a call
    # or a comment boundary, including across lines.
    if re.search(r"""["'`]|/\*""", code) or not code.endswith("}"):
        return "", ""
    name = re.escape(bare_name(unit.symbol))
    if not re.match(rf"func\s+(?:\([^()]*\)\s+)?{name}\s*\(", code):
        return "", ""
    return body, code


async def _confirms_object(
    repo: CodeRepo, org: str, ns: str, pair: PreviewPair, head: CodeUnit, other: CodeUnit
) -> bool:
    """Check the action in verb position and distinguish compound objects."""
    name = bare_name(other.symbol)
    tokens = code_tokens(name)[1:]
    if not 2 <= len(tokens) <= 3 or tokens[0] != pair.action:
        return False
    if not pair.modifier:
        return tokens == [pair.action, pair.operand] and not pair.detail
    # A qualifier must match either the helper or its caller's declaring
    # type. Check an abbreviated object against the caller's own words.
    receiver = head.symbol.split("::")[-2].lower() if "::" in head.symbol else ""
    if (
        len(tokens) != 3
        or tokens[1] not in (pair.modifier, receiver)
        or not (
            tokens[2] == pair.operand
            or (len(tokens[2]) >= 4 and pair.operand.startswith(tokens[2]))
        )
    ):
        return False
    if tokens[1:] == [pair.modifier, pair.operand] and not pair.detail:
        return True
    package, sep, _ = head.symbol.partition("::")
    if not (head.path.endswith(".go") and package and sep and other.symbol == f"{package}::{name}"):
        return False
    if not head.body or not other.body:
        verified = await checked_chunks(repo, org, ns, pair.model, {0: head, 1: other})
        if not verified:
            return False
        head, other = verified[0], verified[1]
    body, caller = _go_function(head)
    _, helper = _go_function(other)
    if not caller or not helper:
        return False
    # An unqualified call cannot reach a method. A parameter or local binding
    # with the same name can shadow a package function.
    if (
        not re.match(rf"func\s+{re.escape(name)}\s*\(", helper)
        or len(re.findall(rf"\b{re.escape(name)}\b", caller)) != 1
    ):
        return False
    call = re.search(rf"(?<![\w.]){re.escape(name)}\s*\(\s*([\w.]+)\s*\)", caller)
    if not call or caller[: call.start()].rstrip().endswith("."):
        return False
    # Token sets drop repeats and single-letter selectors. Keep the exact
    # terminal field and its owner so order.address.X cannot match address.
    base, _, field = call[1].lower().rpartition(".")

    def argument(owner: str, noun: str) -> bool:
        return field == owner + noun or (field == noun and base.rsplit(".", 1)[-1] == owner)

    if not argument(pair.modifier, pair.operand):
        if not argument(tokens[1], tokens[2]):
            return False
        line = caller[: call.start()].count("\n")
        if not line:
            return False
        note = body.strip().split("\n")[line - 1].strip()
        # A note about a different object can contain every requested word.
        subject = re.escape(bare_name(head.symbol))
        owner = re.escape(tokens[1])
        if _TRACE_EXCLUSION.search(note) or not re.fullmatch(
            rf"//\s*(?:[a-z]+ (?:an? |the )?{subject} with (?:an? |the )?)?"
            rf"{pair.action}(?: of)? (?:an? |the |its )?{pair.modifier} "
            rf"(?:{owner}(?:'s)? )?{pair.operand}\.?",
            note,
            re.I,
        ):
            return False
    target = set(code_tokens(helper))
    return all(
        w in target or w + "s" in target or (w.endswith("y") and w[:-1] + "ies" in target)
        for w in pair.detail
    )


async def _mirrored_test(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[CodeUnit],
    other: CodeUnit,
    units: list[CodeUnit],
    pair: PreviewPair,
) -> list[tuple[int, CodeUnit]]:
    """Trade a duplicate test for a second operation in the same package."""
    head = files[0]
    name = bare_name(head.symbol).lower()
    target = bare_name(other.symbol)
    if (
        not _source_function(head)
        or not _source_function(other)
        or name not in pair.subject
        or not target.isidentifier()
        or any(_source_function(u) for u in files[1:])
        or sum(bare_name(u.symbol).lower() == name for u in units) != 1
    ):
        return []
    tests = [i for i, u in enumerate(files) if is_test_path(u.path)]
    if len(tests) != 1:
        return []
    test = files[tests[0]]
    if (
        test.kind != "function"
        or test.via != "both"
        or bare_name(test.symbol).lower() not in {"test" + name, "test_" + name}
        or len({u.path.rpartition("/")[0] for u in (head, test, other)}) != 1
        or len({u.path.rpartition(".")[2] for u in (head, test, other)}) != 1
    ):
        return []
    if not await _confirms_object(repo, org, ns, pair, head, other):
        return []
    return [(tests[0], other)]


def _test_slots(
    files: list[CodeUnit], others: list[CodeUnit], locations: int
) -> list[tuple[int, CodeUnit]]:
    """Keep the strongest test. Two tests can corroborate a single implementation."""
    tests = [i for i, u in enumerate(files) if is_test_path(u.path)]
    if not locations or len(tests) < 2:
        return []
    if len(tests) < len(files) and (locations < 2 or not any(_source_function(u) for u in files)):
        return []
    sources = [u for u in others if _source_function(u)]
    return list(zip(reversed(tests[1:]), sources, strict=False))


def _distinct_files(org: str, ns: str, units: list[CodeUnit], limit: int) -> list[CodeUnit]:
    cfg = repo_for_namespace(org, ns)
    prefixes = cfg.path_prefixes if cfg else ()
    files: list[CodeUnit] = []
    for u in units:
        if (
            not 1 <= u.start_line <= u.end_line < 2**32
            or len(u.path) > 1024
            or not _safe_path(u.path)
            or "\0" in u.path
            or not under_prefixes(prefixes, u.path)
            or any(f.path == u.path for f in files)
        ):
            continue
        files.append(u)
        if len(files) == limit:
            break
    return files


def _card(u: CodeUnit) -> CodeUnit:
    return CodeUnit(
        unit_id=u.unit_id,
        path=u.path,
        start_line=u.start_line,
        end_line=u.end_line,
        symbol=u.symbol,
        kind=u.kind,
        tier=u.tier,
        score=u.score,
        via=u.via,
        lexical_rank=u.lexical_rank,
        vector_rank=u.vector_rank,
        elided=True,
        granularity="card",
        next="code.read",
    )


async def _locations(
    repo: CodeRepo,
    org: str,
    ns: str,
    units: list[CodeUnit],
    budget: int,
    result: CodeSearchResult,
    limit: int,
) -> tuple[list[CodeUnit], int]:
    extra = (
        2
        if result.preview_locations
        else int(bool(result.preview_terms or result.preview_trace or result.preview_pair))
    )
    ranked = _distinct_files(org, ns, units, limit + extra)
    files, others = ranked[:limit], ranked[limit:]
    cards: list[CodeUnit] = []
    spent = 0
    for u in files:
        card = _card(u)
        cost = estimate_unit_tokens(card)
        if budget and spent + cost > budget:
            return cards, spent
        cards.append(card)
        spent += cost
    if not others:
        return cards, spent
    delegate = (
        await delegate_slot(
            repo, org, ns, files, others[0], result.preview_terms, result.preview_model
        )
        if result.preview_terms
        else None
    )
    swaps = (
        [(delegate, others[0])]
        if delegate is not None
        else _test_slots(files, others, result.preview_locations)
    )
    if result.preview_trace is files[0] and limit == _MAX_FILES and not swaps:
        swaps = _trace_swap(files, others[0], units)
    if result.preview_pair and limit == _MAX_FILES and not swaps and result.budget is None:
        swaps = await _mirrored_test(repo, org, ns, files, others[0], units, result.preview_pair)
    for slot, replacement in swaps:
        card = _card(replacement)
        total = spent - estimate_unit_tokens(cards[slot]) + estimate_unit_tokens(card)
        if budget and total > budget:
            break
        cards.pop(slot)
        cards.append(card)
        spent = total
        if delegate is not None:
            result.retrieval_work["preview_delegates"] = 1
    return cards, spent


async def _verify(
    repo: CodeRepo,
    org: str,
    ns: str,
    spans: list[CodeReadRange],
    indexed_extents: dict[str, tuple[int, str | None]],
    budget: Budget | None,
    reader: read.PreviewReader | None,
) -> bool:
    seconds = _MAX_SECONDS
    if budget is not None:
        seconds = min(seconds, (budget.left_ms() - _PAGE_RESERVE_MS) / 1000)
        if seconds <= 0:
            budget.drop("preview skipped")
            return False
    try:
        with ch.stops_when_cut(), ch.statement_timeout(seconds):
            async with asyncio.timeout(seconds):
                await read.fill_verified_ranges(
                    repo,
                    org,
                    ns,
                    spans,
                    max_source_bytes=_MAX_BYTES,
                    indexed_extents=indexed_extents,
                    preview_reader=reader,
                )
        return True
    except Exception as exc:
        # An optional source read may fail. Authorization failures must reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        if isinstance(exc, TimeoutError) and budget is not None and seconds < _MAX_SECONDS:
            budget.drop("preview cut at the deadline")
        else:
            degradations.partial("code_index", "preview_unavailable", exc)
        return False


def _lines(span: CodeReadRange) -> list[str]:
    if (
        span.status != "complete"
        or len(span.windows) != 1
        or not re.fullmatch("[a-f0-9]{40}", span.indexed_commit)
    ):
        return []
    window = span.windows[0]
    if (window.start_line, window.end_line) != (span.start_line, span.end_line):
        return []
    # Count only LF, keep tabs and CRLF, and omit a long line rather than quote a prefix.
    lines = list(StringIO(window.text, newline="\n"))
    if len(lines) != span.end_line - span.start_line + 1:
        return []
    return [
        f"{n}\t{line}"
        for n, line in enumerate(lines, span.start_line)
        if len(line.removesuffix("\n").removesuffix("\r")) <= _LINE_CHARS
    ]


async def serve_preview(
    repo: CodeRepo,
    org: str,
    ns: str,
    res: CodeSearchResult,
    ranked: list[CodeUnit],
    token_budget: int,
    *,
    paths_only: bool,
) -> None:
    # A file shortlist is not a contiguous page of the unit pool.
    res.units, res.tokens_returned = await _locations(
        repo, org, ns, ranked, token_budget, res, _MAX_PATHS if paths_only else _MAX_FILES
    )
    res.preview_terms = frozenset()
    res.preview_model = None
    res.preview_locations = 0
    res.preview_trace = None
    res.preview_pair = None
    if len(res.units) < max(len(ranked), len(res.pool)):
        res.retrieval_work["paths_omitted" if paths_only else "preview_omitted"] = 1
    res.pool = []
    res.history = {}
    if paths_only or not res.units or res.abstain:
        return
    spans = [
        CodeReadRange(
            path=u.path,
            start_line=u.start_line,
            end_line=min(u.start_line + _MAX_LINES - 1, u.end_line),
            status="not_indexed",
        )
        for u in res.units
    ]
    extents = {
        u.path: (u.end_line, res.preview_revisions.get((u.unit_id, u.pointer))) for u in res.units
    }
    if not await _verify(repo, org, ns, spans, extents, res.budget, res.preview_reader):
        return
    # Give each file one line before spending any remaining tokens on its neighbours.
    windows = [_lines(span) for span in spans]
    for i in range(_MAX_LINES):
        for pos, lines in enumerate(windows):
            u, span = res.units[pos], spans[pos]
            if i >= len(lines):
                continue
            candidate = u.model_copy(
                update={
                    "body": u.body + lines[i],
                    "next": f"code.read expected_commit={span.indexed_commit}",
                    "granularity": "preview",
                    "elided": False,
                }
            )
            delta = estimate_unit_tokens(candidate) - estimate_unit_tokens(u)
            if not token_budget or res.tokens_returned + delta <= token_budget:
                res.units[pos] = candidate
                res.tokens_returned += delta
            else:
                # A cheaper later line cannot replace the start of this hit.
                windows[pos] = []
