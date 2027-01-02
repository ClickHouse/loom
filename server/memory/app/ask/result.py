"""What memory.ask returns: the result record, the citations parsed from an
answer, the grounding label and the synthesis pool's composition."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any, Literal

from server.memory.app.ask.prompts import _INFERENCE_MARK, _WORLD_KNOWLEDGE_MARK
from server.memory.domain import provenance
from server.memory.domain.ask_definitions import other_claims
from server.memory.domain.prompt_fence import printed_key

AnswerGrounding = Literal["", "memory", "mixed"]


def answer_grounding(answer: str, *, allow_world: bool) -> AnswerGrounding:
    """'' for no answer; 'mixed' when the synthesizer marked a bridged or
    inferred sentence under allow_world; otherwise 'memory'."""
    if not (answer or "").strip():
        return ""
    low = answer.lower()
    if allow_world and (_INFERENCE_MARK in low or _WORLD_KNOWLEDGE_MARK in low):
        return "mixed"
    return "memory"


@dataclass
class MemoryAskResult:
    answer: str = ""
    # The copied class of the records the answer, its notes and the entities it followed
    # were built from (`answer_class`); `imported` until a route names them: a precedent,
    # a record or a route that reads them otherwise is served as copied.
    source_class: str = "imported"
    # synthesized | retrieval_only | abstained | record
    source: str = "synthesized"
    abstain: bool = False
    abstain_reason: str = ""
    # The memory_keys the answer drew on (its citations).
    memory_keys: list[str] = dc_field(default_factory=list)
    # Knowledge passages shown to the synthesizer.
    knowledge_hits: int = 0
    # The hits whose passage the block given to the model held, for the read receipts.
    knowledge_passages: list[Any] = dc_field(default_factory=list)
    # The raw retrieved memories (MemorySearchOutput.results) so callers can
    # still inspect the sources behind the answer.
    results: list[Any] = dc_field(default_factory=list)
    embedding_model: str = ""
    # Synthesis routing (see memory.domain.synth_policy). Empty unless synthesized.
    synth_model: str = ""
    route_tier: str = ""
    route_reason: str = ""
    escalated: bool = False
    # Dated raw turns the second synthesis read.
    when_evidence_turns: int = 0
    # Facet completion: the key facets pulled and rows added.
    facets: list[str] = dc_field(default_factory=list)
    facet_memories_added: int = 0
    # Answer-vs-citation audit (memory.app.answer_consistency).
    # "" when the check did not run.
    consistency: str = ""
    consistency_score: float = 0.0
    consistency_note: str = ""
    # The cited memory the answer contradicted, by key, when the verdict was
    # CONTRADICTED and the judge named one (the handler turns
    # it into a `contradicted` usage event on that memory). Internal; the wire
    # carries the same key inside consistency_note.
    contradicted_key: str = ""
    # Under consistency_mode="deferred" the judge has not run
    # yet; this awaitable runs it (and the precedent store that waits on the
    # verdict) after the response. None when the check ran inline or is off.
    deferred_consistency: Any = None
    # Identifier chase: hops walked from the question's
    # identifiers through the identifiers the injected memories name, and
    # how many memories those hops added to the window.
    identifier_chase_hops: int = 0
    identifier_chase_added: int = 0
    # Similarity knee: "" when the cut was off or skipped;
    # otherwise knee | floor | kept_all, with the counts.
    gate_mode: str = ""
    gate_kept: int = 0
    gate_dropped: int = 0
    # The question's premise against pinned / verified memories in the window:
    # the trusted key it contradicts, and a one-line note.
    premise_conflict: str = ""
    premise_note: str = ""
    # The synthesizer's own premise verdict for the answer
    # returned — "supported", "unsupported", or "" when the line was off or
    # did not parse.
    premise_verdict: str = ""
    # "fired" when the synthesis call carried the
    # computed attribution note under the question, "" otherwise.
    attribution_note: str = ""
    # Reading depth: "excerpt" or "raw"; empty unless synthesized.
    depth: str = ""
    deep_fired: bool = False
    decomposed: list[str] = dc_field(default_factory=list)
    # Superseded rows dropped from the synthesis pool, and the
    # chunk/summary sentences that restated them masked.
    superseded_dropped: int = 0
    stale_sentences_masked: int = 0
    # Bridge entities the second hop followed (a chain question
    # "the X of the Y of Z" re-retrieves around the entity the first hop
    # resolved). Empty when the question is not a chain or nothing bridged.
    entity_followed: list[str] = dc_field(default_factory=list)
    # What the fail-open legs swallowed, and how wide the pool
    # actually was. `decompose_failed` counts sub-question retrievals that
    # raised (0 = every part was retrieved); `pool_k` is the widened top_k the
    # retrieval ran with (0 = the caller's top_k, nothing widened).
    decompose_failed: int = 0
    pool_k: int = 0
    # "memory" = every sentence from the memories; "mixed" = the answer
    # bridged with general knowledge under world_knowledge="allow" and marked
    # the sentences that did; "" = no synthesis ran.
    grounding: AnswerGrounding = ""
    # Raw turns of batches still waiting for extraction that were read into
    # the window; 0 when nothing was pending or matched.
    pending_evidence: int = 0
    deep_reason: str = ""
    deep_selector: str = ""
    deep_keys: list[str] = dc_field(default_factory=list)
    deep_chars: int = 0
    # "single" / "empty_block" / "deep_failed" / "" (see the
    # wire model).
    deep_first: str = ""
    # How many synthesis-family calls ran.
    synth_calls: int = 0
    # Code-plane grounding rows in the synthesis pool (source
    # "code_index"); 0 when the code plane is unbound, disabled or found nothing.
    code_hits: int = 0
    # What the synthesizer's pool was made of — fact rows and
    # verbatim chunk rows (code rows are `code_hits`). The wire's `results`
    # and `memory_keys` list facts only, so without these two counts a
    # window that lost its chunks was invisible from the ledger.
    pool_facts: int = 0
    pool_chunks: int = 0
    # Estimated tokens per block of the synthesis prompt
    # (system, notes, window, chunks, code, chase, knowledge, raw_turns,
    # timeline, recent, scratchpad, elision, graph, question, other), summed
    # over the ask's synthesis-family calls; chars/4, the listing budget's
    # estimate. Empty when nothing was synthesized.
    prompt_blocks: dict[str, int] = dc_field(default_factory=dict)
    # Computed timeline: dated memories the synthesizer was
    # given with their deltas to the question date; 0 when the block did not run.
    timeline_rows: int = 0
    # Synthesis-window token budget (memory.domain.ask_budget): the estimated input
    # tokens of the memories the synthesizer saw, and how many ranked memories
    # the caller's `token_budget` cut from the window (0 = no budget or all fit).
    context_tokens_est: int = 0
    context_trimmed: int = 0
    # Session-summary hits (source="summary", the always-on RRF leg) that
    # survived into the synthesis window. Zero on a workload means the leg's
    # 22k LLM calls a day buy nothing there.
    summary_hits: int = 0
    # The ANSWER count was rewritten from the model's own ITEMS verdicts:
    # the list said N, the model said something else.
    count_recomputed: bool = False


def answer_class(rows: Iterable[Any], passages: Iterable[Any] = ()) -> str:
    """The class an answer built from `rows` (memory hits), the other claims of the
    definitions among them and the knowledge `passages` is served under: the copied class
    of the strictest of them (`provenance.copied_of`). A hit and a passage carry the class
    their row stores, or none: a code hit keeps none, and a row stored before rows kept a
    class, or read by a statement that selects none, holds ''. So '' is no class, and
    counts as copied. Another claim carries the class it is served under, `imported` for a
    head that stores none (`provenance.fenced_class`). Some hits carry a computed class
    instead. A chunk, session digest, entity summary or observation hit names the copied
    class of the text it repeats, so its '' is Loom's own text and adds none
    (`provenance.hit_class`). A search's derived aggregate names the copied class of the
    memories it counts, and `derived` for '', their being written in Loom
    (`search.evidence._derived_evidence_hit`), so it never holds ''."""
    listed = list(rows)
    held = [*(claim for m in listed for claim in other_claims(m)), *passages]
    classes = [
        *(c for r in listed if (c := provenance.hit_class(r)) is not None),
        *(str(getattr(r, "source_class", "") or "") for r in held),
    ]
    return provenance.copied_of(*classes)


def _is_chunk_hit(r: Any) -> bool:
    return str(getattr(r, "memory_key", "") or "").startswith("chunk:")


def pool_composition(memories: list[Any]) -> tuple[int, int]:
    """(fact rows, verbatim chunk rows) in a synthesis pool.
    Code-plane rows (source "code_index") are neither: they are `code_hits`."""
    facts = chunks = 0
    for m in memories or []:
        if _is_chunk_hit(m):
            chunks += 1
        elif (getattr(m, "source", "") or "") != "code_index":
            facts += 1
    return facts, chunks


def _keys_of(memories: list[Any]) -> list[str]:
    """Ordered, de-duplicated memory_keys of the given memories."""
    seen: set[str] = set()
    out: list[str] = []
    for m in memories:
        k = getattr(m, "memory_key", "") or ""
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


_CITE_MARKER_RE = re.compile(r"\[([^\[\]]+)\]")
# The other shapes the cheap-tier models write for a key shown as [key]:
# "(#key)", "(#key, #key2)" and a bare "#key" token. Measured on 1,986
# memory.ask answers from gpt-4.1-mini: brackets 570, parentheses
# 659, bare "#key" 661, none 96 — unparsed, two thirds of cited answers read
# as uncited, which escalates the cheap tier, blocks the precedent store and
# fires the deep pass on every call under depth=auto. Every candidate is
# window-filtered below, so a token that is not a window key cites nothing.
# A bare token starts at a letter and runs over the characters a printed key holds
# (`prompt_fence.fence_label`), a `#` only before a closing number, as a turn's key
# holds it (`turn:<session>:<minute>#2`): a key that holds `@`, `+` or a letter outside
# ASCII is read whole, and "#a/#b" stays two tokens.
_CITE_HASH_RE = re.compile(r"#\s*`?([^\W\d_][\w.:/@+\-]{2,}(?:#\d+)?)`?")
# The ASCII run such a token starts with, where a letter of another script follows it:
# an answer in a script written without spaces cites "#ci_cacheによると".
_CITE_ASCII_HEAD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.:/@+\-]{2,}(?=[^\x00-\x7f])")
_CITE_PAREN_RE = re.compile(r"\(([^()]{3,400})\)")


def _keys_cited(answer: str, memories: list[Any]) -> list[str]:
    """The grounding memories the answer cites — as "[key]", "(#key, #key2)" or
    a bare "#key" — in grounding order, a definition's other claims after it. Empty
    when nothing matches (caller falls back to citing every grounding memory rather
    than nothing). A key is cited as stored or as the prompt prints it, by the fence's
    label rule (`prompt_fence.printed_key`), and is returned as stored; two keys the
    prompt prints alike are both cited by that form."""
    # Normalise the marker text: gpt-4o-mini-class models write
    # "[#user_task_deadline]" or "[`key`]" for a key shown as "[key]" — most
    # cheap answers carry a "#" prefix, which would read as "cited nothing" and
    # escalate every one of them. A space after a colon ("[summary: week-12]")
    # is the same stored key with the space removed.
    marked: set[str] = set()
    for m in _CITE_MARKER_RE.finditer(answer):
        token = m.group(1).strip().strip("`").lstrip("#").strip()
        if not token:
            continue
        marked.add(token)
        joined = re.sub(r"\s*:\s*", ":", token)
        if joined != token:
            marked.add(joined)
    # "(#key, #key2)" and bare "#key": each comma- or space-separated token
    # inside a parenthesis, and each #-prefixed token anywhere. Only tokens
    # that ARE a window key survive the filter below, so prose in
    # parentheses cites nothing.
    for m in _CITE_PAREN_RE.finditer(answer):
        for tok in re.split(r"[,\s;]+", m.group(1)):
            marked.add(tok.strip().strip("`").lstrip("#").rstrip(".").strip())
    for m in _CITE_HASH_RE.finditer(answer):
        token = m.group(1)
        # With and without the punctuation a sentence or a next token leaves at its end.
        marked.update((token.rstrip("."), token.rstrip(".:/@+-")))
        if head := _CITE_ASCII_HEAD_RE.match(token):
            marked.add(head.group(0).rstrip(".:/@+-"))
    marked.discard("")
    if not marked:
        return []
    out: list[str] = []
    for m in memories:
        # A definition's other claims are printed under it, each under its own key.
        for k in (getattr(m, "memory_key", "") or "", *(o.memory_key for o in other_claims(m))):
            if k and k not in out and (k in marked or printed_key(k) in marked):
                out.append(k)
    return out


# A bracket the synthesizer uses for a bridged or inferred sentence, not a key.
_GROUNDING_MARKS = frozenset({"general knowledge", "inferred"})
# memory_key, key, and citation are labels in front of a key. summary: is the
# key itself (a session summary is summary:<session>), the same way chunk: is.
_LABEL_RE = re.compile(
    r"^(?:memory[\s_-]?key|key|citation)\s*:\s*(.+)$",
    re.IGNORECASE,
)


def _tidy_citation_gaps(text: str) -> str:
    """Spaces a removed marker leaves, including the space before a stop."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r" +([,.;:!?])", r"\1", text)
    return text.strip()


def _marker_body(inner: str, keys: set[str]) -> str | None:
    """The key a bracket should name. '' keeps the bracket (a grounding mark).
    None drops a marker that is not a key and not one compact token."""
    raw = inner.strip()
    if raw.lower() in _GROUNDING_MARKS:
        return ""
    compact = raw.strip("`").strip()
    if compact in keys:
        return compact
    # "[summary: week-12]" is the stored key summary:week-12.
    joined = re.sub(r"\s*:\s*", ":", compact)
    if joined in keys and not re.search(r"\s", joined):
        return joined
    labeled = _LABEL_RE.match(raw)
    if labeled:
        value = labeled.group(1).strip().strip("`").lstrip("#").strip()
        if not value or re.search(r"\s", value):
            return None
        return value
    if re.search(r"\s", raw):
        found = re.findall(r"[A-Za-z0-9_.:/@+\-]{2,}", raw)
        for tok in reversed(found):
            token = str(tok).lstrip("#")
            if token in keys:
                return token
        return None
    body = compact.lstrip("#").strip("`").strip()
    if body and not re.search(r"\s", body):
        return body
    return None


def _paren_is_keys(inner: str) -> list[str] | None:
    """The #key tokens of a parenthesis that holds nothing else, else None."""
    tokens = _CITE_HASH_RE.findall(inner)
    if not tokens:
        return None
    rest = _CITE_HASH_RE.sub(" ", inner)
    if re.search(r"[A-Za-z0-9]", rest):
        return None
    return tokens


def _normalize_inline(text: str, keys: set[str]) -> str:
    def bracket(match: re.Match[str]) -> str:
        body = _marker_body(match.group(1), keys)
        if body is None:
            return ""
        if body == "":
            return match.group(0)
        return f"[{body}]"

    def paren(match: re.Match[str]) -> str:
        tokens = _paren_is_keys(match.group(1))
        if tokens is None or any(tok not in keys for tok in tokens):
            return match.group(0)
        return " ".join(f"[{tok}]" for tok in tokens)

    def bare(match: re.Match[str]) -> str:
        tok = match.group(1)
        return f"[{tok}]" if tok in keys else match.group(0)

    text = _CITE_MARKER_RE.sub(bracket, text)
    text = _CITE_PAREN_RE.sub(paren, text)
    if keys:
        text = _CITE_HASH_RE.sub(bare, text)
    return text


def _strip_citations(text: str, keys: set[str]) -> str:
    def paren(match: re.Match[str]) -> str:
        return "" if _paren_is_keys(match.group(1)) is not None else match.group(0)

    def bare(match: re.Match[str]) -> str:
        return "" if match.group(1) in keys else match.group(0)

    text = _CITE_MARKER_RE.sub("", text)
    text = _CITE_PAREN_RE.sub(paren, text)
    if keys:
        text = _CITE_HASH_RE.sub(bare, text)
    return text


def format_answer_citations(answer: str, keys: list[str] | None, *, mode: str) -> str:
    """The answer text for `citations`. `inline` rewrites each marker to `[key]`.
    `none` removes markers; the caller still returns `keys` on `memory_keys`.
    A `[general knowledge]` or `[inferred]` mark stays under `inline`. An answer
    whose markers are already `[key]` is returned unchanged."""
    text = answer or ""
    known = {k for k in (keys or []) if k}
    out = _strip_citations(text, known) if mode == "none" else _normalize_inline(text, known)
    if out == text:
        return text
    return _tidy_citation_gaps(out)
