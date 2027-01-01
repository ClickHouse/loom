"""CodeUnit assembly and token budgeting for code.* responses.

Ordinary budgets elide whole bodies, keeping the signature and source pointer.
A single budgeted edit can return a verified window of whole lines. The answer
identifies its revision and the ranges the caller can read to complete it.
"""

from __future__ import annotations

import ast
import io
import json
import math
import re
import tokenize
from collections.abc import Callable, Sequence
from itertools import islice
from pathlib import PurePosixPath
from typing import Annotated, Any, Final

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from server.code.domain.lesson import CodeLesson
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.symbol_documentation import symbol_description_preview
from server.core.content_tag import CONTENT
from server.core.invisible_chars import json_literal
from server.core.read_envelope import Coverage, ReplyBudget, current_budget
from server.memory.domain import prompt_fence
from server.settings import settings

# Characters per token by content kind, measured with o200k_base over 300 randomly
# sampled chunks per kind from a ClickHouse index (cl100k within 1%): cpp 4.33, h 4.38,
# py 4.20, md 4.23, json 4.75 — the plain bytes/4 is right, slightly conservative, for
# those — but sql 3.43, sh 3.68, xml 3.74, yaml 2.78, where bytes/4 UNDER-counts by
# 14–44%. Kinds that measured at or above 4 keep 4.0 (a low estimate is the one that
# breaks a budget).
CHARS_PER_TOKEN: dict[str, float] = {
    "sql": 3.4,
    "sh": 3.7,
    "xml": 3.7,
    "yaml": 2.8,
    "default": 4.0,
}
# Keep the size bound in integer arithmetic even for very large budgets.
_MAX_CHARS_PER_TOKEN = math.ceil(max(CHARS_PER_TOKEN.values()))
_KIND_BY_EXT: dict[str, str] = {
    "sql": "sql",
    "sh": "sh",
    "bash": "sh",
    "zsh": "sh",
    "xml": "xml",
    "yaml": "yaml",
    "yml": "yaml",
}


def kind_of_path(path: str) -> str:
    ext = PurePosixPath(path or "").suffix.lstrip(".").lower()
    return _KIND_BY_EXT.get(ext, "default")


def rate_table() -> tuple[list[str], list[float]]:
    """(extensions, characters per token): every extension with a rate of its own, for
    a statement that maps a lower-cased extension through `transform` the way
    `kind_of_path` does; any other extension takes `CHARS_PER_TOKEN["default"]`."""
    exts = sorted(_KIND_BY_EXT)
    return exts, [CHARS_PER_TOKEN[_KIND_BY_EXT[ext]] for ext in exts]


def estimate_tokens(text: str, path: str = "") -> int:
    """Token estimate for raw text of the kind `path` implies (default 4
    chars/token). Serving cost of a UNIT goes through estimate_unit_tokens,
    which counts the JSON envelope the agent actually ingests."""
    return int(len(text) / CHARS_PER_TOKEN.get(kind_of_path(path), 4.0))


def _json_len(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def estimate_json_tokens(value: Any) -> int:
    """Wire cost of a JSON value the agent ingests: the serialized length at the default
    rate (the envelope — keys, quotes, escapes — is what is paid, not the bare text).
    Used for rows that are not units: outline entries, candidate lists."""
    return int(_json_len(value) / 4.0)


def utf16_len(text: str) -> int:
    """JavaScript string length, which Mermaid's maxTextSize compares. A lone surrogate
    counts one unit, as it does in JavaScript."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def estimate_unit_tokens(unit: CodeUnit, *, body: str | None = None) -> int:
    """What serving this unit costs the agent: the JSON-serialized fields
    (keys, quotes, escaped newlines and quotes in the body) at the body's
    kind rate. Measured on 50 real code.search responses: the envelope is
    +46% over the bare bodies, and sum(len(body)//4) under-counted the
    served response by 22%; len(json)//4 was within 3.4%."""
    b = unit.body if body is None else body
    meta = unit.model_dump(exclude={"body"})
    meta_cost = _json_len(meta) / 4.0
    body_cost = (_json_len(b) - 2) / CHARS_PER_TOKEN.get(kind_of_path(unit.path), 4.0) if b else 0.0
    return int(meta_cost + body_cost)


# How a reply says its token counts are estimated; the rates are CHARS_PER_TOKEN's.
TOKENIZER_NOTE = (
    "Token counts are estimates: characters divided by 4 (3.4 for SQL, 3.7 for shell and XML, "
    "2.8 for YAML), measured against o200k_base; current Claude models can count up to about "
    "35 % more tokens for the same text, and other tokenizers differ too."
)
# The MCP tools whose replies run to `mcp_reply_max_chars` (loom_op runs the ops no listing
# names): tools/list hints the listed ones, and every Codex setup gives each an output token
# limit. A config.toml written before a tool joins gets its table only from a re-run of
# `loom install --client codex` or a hand edit, which the tool's changelog entry asks for.
LARGE_REPLY_TOOLS: tuple[str, ...] = ("loom_code_read", "loom_code_rename_plan", "loom_op")


def reply_max_chars() -> int:
    """The most characters a code reply may hold: the request's reply budget, else
    `mcp_reply_max_chars`, which bounds a code reply on every transport. Read per call, so
    a changed setting binds the next reply."""
    return current_budget().chars or settings.mcp_reply_max_chars


def result_size_hint_chars() -> int:
    """The `_meta["anthropic/maxResultSizeChars"]` value tools/list declares for
    LARGE_REPLY_TOOLS: a margin over `mcp_reply_max_chars` for the transport's own notes,
    never a second budget (100,000 at the default)."""
    return 2 * settings.mcp_reply_max_chars + 4_000


def reply_chars(payload: Any) -> int:
    """An upper bound on the MCP text block the transport writes for `payload`, in
    characters and in UTF-8 bytes: its JSON ASCII-escaped (`json.dumps(..., default=str)`),
    where the block writes a visible non-ASCII character as itself (`tool_text`).
    `payload` is measured as given. Its full dump does not bound what MCP sends of it: MCP
    adds notes beside it and names a tool in each continuation, which can make one longer
    than its dump. A handler that fits its own answer passes `ReplyBudget.as_sent(...)` of
    it, or `ReplyBudget.part_as_sent(...)` of a part it measures apart."""
    return len(json.dumps(payload, default=str))


# The line `lean_results.tool_text` writes before the JSON to say what the markers mean,
# with its line break.
NOTE_LINE_CHARS: Final = len(prompt_fence.UNTRUSTED_NOTE) + 1


def note_chars(fenced: Any, count: int) -> int:
    """The line on the markers (`NOTE_LINE_CHARS`) for `fenced`, a value as the transport
    fences it, in which the fence fenced `count` strings: when it fenced any, or when the
    value holds a marker (`prompt_fence.has_fence`), one an op wrote on a line or one its
    text holds as read, such as a csv cell or a Loom-written document; else 0. A transport
    that fences copied text (`ReplyBudget.fences_copied_text`, MCP) alone writes the line."""
    if count or prompt_fence.has_fence(json_literal(fenced, default=str)):
        return NOTE_LINE_CHARS
    return 0


def text_block_chars(
    sent: Any, budget: ReplyBudget, coverage: Coverage | None = None, *, noted: bool = False
) -> int:
    """An upper bound on the text block `lean_results.tool_text` writes for `sent`, an answer
    as the transport writes it (`ReplyBudget.as_sent`), whose coverage block is `coverage`:
    its JSON by `reply_chars`, and the lines before it that say what the markers mean and
    the coverage sentence. Not the line on where a read that found nothing looked
    (`searched`), which no answer a handler fits to its budget carries. When the transport
    fences copied text (`ReplyBudget.fences_copied_text`, MCP), the JSON is measured fenced
    (`prompt_fence.fence_untrusted`) with the line on the markers as `note_chars` counts
    it; `noted` counts that line whatever `sent` holds, as for the skeleton of an answer
    whose items or text hold a marker and are measured apart. When the transport writes
    the coverage sentence on a line of its own (`ReplyBudget.writes_coverage_line`), that
    line too."""
    lead = 0
    if budget.fences_copied_text:
        sent, count = prompt_fence.fence_untrusted(sent, prompt_fence.new_nonce())
        lead += NOTE_LINE_CHARS if noted else note_chars(sent, count)
    if budget.writes_coverage_line and coverage is not None and coverage.summary:
        lead += len(coverage.summary) + 1
    return reply_chars(sent) + lead


def fill_budget[T](
    items: Sequence[T], cost: Callable[[T], int], budget: int, *, fill: float = 1.0
) -> tuple[list[T], list[T]]:
    """(kept, left out) of `items`, greedy in order and first fit: an item that does not
    fit what is left of floor(budget * fill) is left out and the walk goes on, so a smaller
    later item can still be kept. `cost` is called once per item; both lists keep the input
    order."""
    if budget < 0 or not 0.0 < fill <= 1.0:
        raise ValueError("budget must be >= 0 and 0 < fill <= 1")
    limit, used = math.floor(budget * fill), 0
    kept: list[T] = []
    left: list[T] = []
    for item in items:
        c = cost(item)
        if c < 0:
            raise ValueError("cost must be >= 0")
        if used + c <= limit:
            kept.append(item)
            used += c
        else:
            left.append(item)
    return kept, left


# Enrichment fields that are omitted from the wire when they hold their
# empty default. They are enrichment around the unit's core shape (risk
# annotations, lessons, cards) and every consumer reads them optionally; the core
# fields — identity, signature, body, elided, tier, score, description — are always
# present so a client can index `hit["elided"]` directly. Measured: a
# card serialised with every default was 322 chars (~80 tokens) of which
# 189 were empty enrichment; dropping them costs the agent nothing and saves
# ~47 tokens per unit, every unit, every call.
_OPTIONAL_WHEN_EMPTY: frozenset[str] = frozenset(
    {
        "body_hash",
        "recent_prs",
        "examples",
        "tests",
        "test_link_state",
        "lessons",
        "lessons_unread",
        "churn",
        "amp",
        "tested",
        "callees",
        "callees_truncated",
        "callers",
        "granularity",
        "next",
        "outline",
        "fan_in",
        "via",
        "lexical_rank",
        "vector_rank",
        "namespace",
    }
)

# Every served unit says which leg found it. `via` names a content leg or both
# (`lexical`, `vector`, `both`), the symbol route, or the other leg that proposed a unit
# neither content leg found. The ranks are 1-based positions inside the leg's pool before
# fusion (0 = the leg did not return this chunk). Computed from the leg results BEFORE the
# fusion priors reorder anything, so they answer "what did each leg say", not "where did
# it end up".
_DEFAULT_GRANULARITY = "unit"


class CodeUnit(BaseModel):
    """An indexed unit or an explicitly marked source window."""

    @model_serializer(mode="wrap")
    def _compact(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for k in _OPTIONAL_WHEN_EMPTY:
            v = data.get(k)
            if v in ("", 0, False, [], {}, None) or (
                k == "granularity" and v == _DEFAULT_GRANULARITY
            ):
                data.pop(k, None)
        if self.granularity == "skeleton":
            data["outline"] = data.get("outline", [])  # the key is the contract, even when empty
        return data

    unit_id: str = ""  # chunk_id or symbol_id
    path: Annotated[str, CONTENT]
    start_line: int = 0
    end_line: int = 0
    symbol: Annotated[str, CONTENT] = ""  # qualified name of the unit's scope ('' for file-level)
    kind: str = ""  # function | class_skeleton | file_header | other | symbol
    signature: Annotated[str, CONTENT] = ""
    body: str = ""  # whole unit, or "" when elided
    elided: bool = False
    # sha256 of the unit's defining retrieval chunk ("" when unknown), even when
    # the body is elided. Large declarations can span several retrieval chunks.
    # Memory-link freshness uses complete normalized declaration fingerprints.
    body_hash: str = ""
    description: Annotated[str, CONTENT] = ""
    # scip | treesitter | overlay (read from the text the request sent) | '' (a chunk)
    tier: str = ""
    score: float = 0.0
    # enrichment blocks (code.symbol fills these; empty lists otherwise)
    recent_prs: Annotated[list[dict[str, Any]], CONTENT] = Field(default_factory=list)
    examples: Annotated[list[dict[str, Any]], CONTENT] = Field(default_factory=list)
    # code.edit_context, for a definition with no test call site to show in `examples`:
    # the first test files `code.test_gate` lists for an edit of it, as {test_path, why,
    # evidence, hop, run} (`why` as in code.test_gate; `hop` and `run` when known). Only
    # a `coverage` or `static_call` row is about the definition itself.
    tests: Annotated[list[dict[str, Any]], CONTENT] = Field(default_factory=list)
    # Beside `tests`: what the index knows of the definition's tests. `executed` or
    # `unexecuted` when a verified coverage run measured it; else `linked` when a call
    # chain links a test to it and `unlinked` when none does, which is not proof that no
    # test runs it.
    test_link_state: str = ""
    lessons: list[CodeLesson] = Field(default_factory=list)
    # True when `lessons` was asked for but its read failed or ran past
    # `code_enrich_timeout_s`: the symbol may have lessons this answer does not carry.
    lessons_unread: bool = False
    # risk annotations + one-hop context (code.search fills these when
    # annotate=True; see code/app/risk.py for exact semantics — churn
    # is a floor bounded by PR-history coverage, tested means "a mapped
    # in-process test reaches this path", amp is 1-hop caller count)
    churn: int = 0
    amp: int = 0
    tested: bool = False
    # code.search: {name, path, line} per callee the repository defines, `path` and
    # `line` the call site. code.edit_context, for a name that resolved to one
    # declaration: at most eight, in call order, each with the callee's `signature` too.
    callees: Annotated[list[dict[str, Any]], CONTENT] = Field(default_factory=list)
    # code.edit_context: True when the callee read stopped among the definition's own
    # callees, so it may call more of the repository's functions than `callees` lists.
    callees_truncated: bool = False
    # code.edit_context, for a name that resolved to one declaration: the production call
    # sites into it, test paths left out, as code.symbol's `uses_brief` block {count,
    # files, top, truncated, epistemic}, or {count_floor, skipped: "hub", epistemic}
    # for a hub, whose callers code.callers lists.
    callers: Annotated[dict[str, Any], CONTENT] = Field(default_factory=dict)
    # how the body was served: "unit" (whole semantic unit), "card"
    # (signature+doc+pointer, body elided), "file" (expanded to the whole
    # indexed file under a generous budget), "skeleton" (a large class or
    # struct: the class text with method bodies elided, plus `outline`),
    # "window" (verified lines in a budgeted single edit) or "preview"
    # (numbered lines from the start of a search hit, keeping its full span).
    granularity: str = "unit"
    # the one pasteable escalation when the body was withheld
    next: str = ""
    # granularity="skeleton" only: the container's member declarations in
    # source order — {kind, qualified_name, signature, start_line, end_line,
    # tier} — each one code.symbol call away. Empty otherwise (omitted).
    outline: Annotated[list[dict[str, Any]], CONTENT] = Field(default_factory=list)
    # How much of the repo depends on this unit: live call sites reaching its symbol
    # with test/example/fuzzer/vendor call sites and symbols outside the repo excluded
    # (loom.code_symbol_stats, recomputed weekly). 0 = none, or the stats are not
    # enabled — dropped from the wire either way. Differs from `amp`, which is the
    # one-hop caller count the risk annotator reads live from code_edges.
    fan_in: int = 0
    # provenance: which leg found this unit and where each leg ranked it; dropped from
    # the wire when empty
    via: str = ""
    lexical_rank: int = 0
    vector_rank: int = 0
    # which namespace served this unit: set only by a code.search over several
    # namespaces; "" (off the wire) otherwise
    namespace: str = ""

    @property
    def pointer(self) -> str:
        return f"{self.path}:{self.start_line}-{self.end_line}"


_PYTHON_CLASS_HEADER = re.compile(r"(?m)^(?P<indent>[ \t]*)class[ \t]+(?P<name>\w+)\b")
_PYTHON_CLASS_DOCSTRING = re.compile(
    r"[^\n]*:[ \t]*\n(?P<indent>[ \t]+)(?P<quote>['\"])(?P=quote){2}"
)


def _python_class_without_doc_prefix(unit: CodeUnit) -> CodeUnit:
    """Keep the skeleton from its class header when its docstring repeats the preface."""
    if unit.body.startswith("# … continued from "):
        return unit
    header = _PYTHON_CLASS_HEADER.search(unit.body)
    if header is None or header["name"] != unit.symbol.rsplit("::", 1)[-1]:
        return unit
    prefix = unit.body[: header.start()].removesuffix("\n")
    if not prefix:
        return unit
    match = _PYTHON_CLASS_DOCSTRING.match(unit.body, header.end())
    if (
        match is None
        or not match["indent"].startswith(header["indent"])
        or match["indent"] == header["indent"]
    ):
        return unit
    docstring, closing, _ = unit.body[match.end() :].partition(match["quote"] * 3)
    if closing and docstring.strip("\"' \n").startswith(prefix):
        return unit.model_copy(update={"body": unit.body[header.start() :]})
    return unit


def _without_repeated_context(unit: CodeUnit) -> CodeUnit:
    """Keep retrieval context unless its entire text already occurs in the source."""
    if unit.granularity != "unit" or unit.start_line < 1 or not unit.body:
        return unit
    if unit.kind == "class_skeleton" and unit.path.endswith((".py", ".pyi")):
        return _python_class_without_doc_prefix(unit)
    if unit.kind != "function":
        return unit
    lines = retained_source_lines(
        {"content": unit.body, "start_line": unit.start_line, "end_line": unit.end_line}
    )
    if lines is None:
        return unit
    source = "".join(lines)
    prefix = unit.body[: len(unit.body) - len(source)].strip()
    return unit.model_copy(update={"body": source}) if prefix and prefix in source else unit


def unit_from_chunk(row: dict[str, Any], *, score: float = 0.0) -> CodeUnit:
    return CodeUnit(
        unit_id=str(row.get("chunk_id") or ""),
        path=str(row.get("path") or ""),
        start_line=int(row.get("start_line") or 0),
        end_line=int(row.get("end_line") or 0),
        symbol=str(row.get("scope") or ""),
        kind=str(row.get("kind") or ""),
        body=str(row.get("content") or ""),
        description=str(row.get("context_description") or ""),
        score=round(score, 4),
    )


_SCIP_PLACEHOLDER_SIG = re.compile(r"^\(scip:[0-9a-f]+\)$")


def readable_signature(value: object) -> str:
    """Display a signature without the compiler's overload identity."""
    sig = str(value or "")[:300]
    return "" if _SCIP_PLACEHOLDER_SIG.match(sig) else sig


def symbol_signature(row: dict[str, Any], *, body: str = "") -> str:
    """Display source parameters when the compiler identity supplies no signature."""
    sig = readable_signature(row.get("signature"))
    if not (
        sig == "()"
        and row.get("signature_tier", row.get("tier")) == "scip"
        and row.get("kind") in {"function", "method"}
        and str(row.get("path") or "").lower().endswith((".py", ".pyi"))
    ):
        return sig
    name = str(row.get("qualified_name") or "").rsplit("::", 1)[-1]
    parameters = _python_parameters(body, name) if body and name else ""
    return parameters if readable_signature(parameters) == parameters else ""


def _python_parameters(body: str, name: str) -> str:
    # Read only the first declaration's header and keep the original parameter text.
    source = io.StringIO(body)
    tokens = (
        token
        for token in tokenize.generate_tokens(source.readline)
        if token.type not in {tokenize.COMMENT, tokenize.NL, tokenize.INDENT}
    )
    try:
        head = next(tokens)
        while head.string == "@":
            next(token for token in tokens if token.type == tokenize.NEWLINE)
            head = next(tokens)
        if head.string == "async":
            head = next(tokens)
        if head.string != "def" or next(tokens).string != name:
            return ""

        depth = 0
        start = None
        for token in tokens:
            if token.type in {tokenize.NEWLINE, tokenize.ENDMARKER}:
                break
            if token.type != tokenize.OP:
                continue
            if token.string == "(" and depth == 0:
                start = token.start
            depth += int(token.string in "([{") - int(token.string in ")]}")
            if start is not None and depth == 0:
                if next(tokens).string not in {":", "->"}:
                    break
                start_line, start_col = start
                end_line, end_col = token.end
                source.seek(0)
                lines = list(islice(source, start_line - 1, end_line))
                end = sum(len(line) for line in lines[:-1]) + end_col
                parameters = "".join(lines)[start_col:end]
                statement = ast.parse("def _" + parameters + ": pass").body[0]
                if isinstance(statement, ast.FunctionDef):
                    return f"({ast.unparse(statement.args)})"
                break
    except (StopIteration, SyntaxError, tokenize.TokenError, ValueError, RecursionError):
        # The retained source can use syntax newer than the server interpreter.
        return ""
    return ""


def unit_from_symbol(row: dict[str, Any], *, body: str = "") -> CodeUnit:
    return CodeUnit(
        unit_id=str(row.get("symbol_id") or ""),
        path=str(row.get("path") or ""),
        start_line=int(row.get("start_line") or 0),
        end_line=int(row.get("end_line") or 0),
        symbol=str(row.get("qualified_name") or ""),
        kind="symbol",
        signature=symbol_signature(row, body=body),
        body=body,
        description=symbol_description_preview(str(row.get("doc_comment") or "")),
        tier=str(row.get("tier") or ""),
    )


def remaining_token_budget(token_budget: int, spent: int) -> int:
    """Subtract overhead from a finite budget; keep zero as unlimited."""
    return max(1, token_budget - spent) if token_budget else 0


def budget_units(
    units: list[CodeUnit],
    token_budget: int,
    *,
    bodies: str = "auto",
    preferred_body: int | None = None,
) -> tuple[list[CodeUnit], int]:
    """Two-pass budget fill; zero means unlimited. Returns (units, tokens_used).

    Pass 1 reserves HEAD room (signature + doc + pointer) for as many ranked units as
    fit, so every requested slot is represented at least elided. Pass 2 spends the
    remainder on whole bodies by rank, with a named call and its supporting
    code ahead of outlines when requested. A single pass would break off entirely once fat
    top bodies exhausted the budget — an agent asking for 10 results would silently get
    6, losing the tail pointers (a rank-7 correct answer dropped for want of its
    ~40-token head while rank-3's 1.5K-token body was kept).

    bodies="none" skips pass 2 entirely: every unit ships as a signature+ doc+pointer
    card, elided, with get-the-body one op away. Serving skeleton cards instead of
    bodies cuts ~70-80% of served tokens without hurting localization — the right
    default for survey-shaped queries where the agent will only ever open one of the k
    results.
    """
    if not token_budget and bodies != "none":
        served = [_without_repeated_context(u) for u in units]
        return served, sum(estimate_unit_tokens(u) for u in served)

    # Reserve the exact cards we would send. Unserved bodies need no processing.
    out: list[CodeUnit] = []
    candidates: list[tuple[int, CodeUnit, int]] = []
    used = 0
    for unit in units:
        card = _card_of(unit) if unit.body else unit
        cost = estimate_unit_tokens(card)
        if token_budget and used + cost > token_budget:
            break
        if unit.body and bodies != "none":
            candidates.append((len(out), unit, cost))
        out.append(card)
        used += cost

    def fits(unit: CodeUnit, reserved: int) -> tuple[CodeUnit, int] | None:
        whole = _without_repeated_context(unit)
        # Even before JSON escaping and metadata, this body cannot fit at any rate.
        room = token_budget - used + reserved
        if len(whole.body) >= (room + 1) * _MAX_CHARS_PER_TOKEN:
            return None
        # A short body can cost less than its pointer and free room for a later body.
        total = used - reserved + estimate_unit_tokens(whole)
        return (whole, total) if total <= token_budget else None

    # A named call gets first use of the remaining space. Defer outlines
    # only if it fits, retaining the usual order otherwise.
    reordered = False
    if preferred_body is not None:
        for index, unit, reserved in candidates:
            if index == preferred_body and (choice := fits(unit, reserved)):
                out[index], used = choice
                candidates = [c for c in candidates if c[0] != index]
                candidates.sort(key=lambda c: c[1].kind == "class_skeleton")
                reordered = True
                break
    skipped = []
    for index, unit, reserved in candidates:
        if choice := fits(unit, reserved):
            out[index], used = choice
        elif reordered:
            skipped.append((index, unit, reserved, used))
    # A body shorter than its card can restore room for a higher-ranked
    # result. Such bodies always fit on the first pass.
    for index, unit, reserved, previous in skipped:
        if used < previous and (choice := fits(unit, reserved)):
            out[index], used = choice
    return out, used


def whole_for_card(card: CodeUnit, ranked: CodeUnit) -> CodeUnit | None:
    """The same search hit before elision, when it still makes exactly this card."""
    if not card.elided or not card.unit_id or ranked.elided or not ranked.body:
        return None
    if ranked.granularity != "unit" or ranked.kind != "function" or _card_of(ranked) != card:
        return None
    return _without_repeated_context(ranked)


def _card_of(u: CodeUnit) -> CodeUnit:
    """The unit as an elided card: signature + doc + pointer, body dropped,
    plus the one pasteable escalation (measured to reduce agent flailing
    when a card wins): exact-name symbol fetch, or the pointer form for
    scope-less chunks."""
    return u.model_copy(
        update={
            "body": "",
            "elided": True,
            "granularity": "card",
            "next": (
                f"code.outline path={u.path}"
                if u.outline or u.granularity == "skeleton"
                else f"code.symbol name={u.symbol}"
                if u.symbol
                else f"code.grep pattern=<literal> path_prefix={u.path}"
            ),
        }
    )
