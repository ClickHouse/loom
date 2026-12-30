"""knowledge.synthesize: map-reduce over every served chunk of the named
documents, and a calculation over the named datasets."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Any, get_args

import pydantic

from server.core import request_tail
from server.core.background import gather_or_cancel
from server.core.ch import query_tag, set_query_tag
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.errors import NotFoundError, ValidationError
from server.core.field_classes import Cut
from server.knowledge.api.models_knowledge import (
    KnowledgeDatasetGetInput,
    KnowledgeSynthesizeInput,
    KnowledgeSynthesizeOutput,
    SectionCodeState,
    SynthesizeCalculation,
    _CitedChunk,
)
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.app import (
    discussion_hits,
    document_rules,
    field_masking,
    hit_documents,
    marks_read,
    source_access,
    source_corpus,
)
from server.knowledge.app.datasets import handle_knowledge_dataset_get
from server.knowledge.app.document_reads import served_chunks
from server.knowledge.app.query import dataset_slot, handle_knowledge_query
from server.knowledge.domain import answer_plan as ap
from server.knowledge.domain import datasets as ds
from server.knowledge.domain import mark_notes
from server.knowledge.domain.discussion import CitedSpan
from server.llm import endpoint_posture
from server.observability import degradations
from server.observability.genai import llm_stage
from server.settings.budgets import llm_max_tokens

if TYPE_CHECKING:
    from server.memory.domain.corpus_synthesis import CorpusChunk, ReadChunks

_PLAN_TRIES = 2  # not a setting: one plan, and one more told why the first was refused


async def handle_knowledge_synthesize(
    input: KnowledgeSynthesizeInput,
) -> KnowledgeSynthesizeOutput:
    """Map-reduce over every served chunk of the named documents: windows by section and
    size, one LLM note per window with chunk citations, notes folded into the answer
    (hierarchically when they do not fit one call). Each chunk and each note is data in
    its prompt (`corpus_synthesis.map_prompt`, `reduce_prompt`), where a citation names
    a chunk by its document's address as the prompt printed it; the answer names it by
    the address as stored (`_grounded`). With datasets, a calculation over them
    (`_calculate`) is one more note the answer cites. Cost-cap gated like memory.ask;
    abstains, never guesses, when no server-side LLM runs (LOOM_LLM_PROVIDER=none,
    before any read), there is nothing to read, the namespace is capped, a dataset's
    schema needs an answer, the model would need to ask first or proposes no plan that
    holds, or the answer is empty as written or once citations of what it did not read
    are removed, or still changes on the last pass that grounds it. A synthesis ends
    within `corpus_synthesis.BUDGET_S`: what is still in flight then is cancelled and
    the call abstains `timed_out`."""
    if any(d.kind == "documents" for d in input.datasets):
        raise ValidationError("count documents with knowledge.query", reason="documents_not_served")
    if any(d.kind == "facets" for d in input.datasets):  # before any read
        raise ValidationError(
            "knowledge.synthesize calculates over a source's datasets; "
            "read a facets dataset with knowledge.query",
            reason="facets_not_served",
        )
    if input.include_hidden:  # before any read
        document_rules.require_person("include_hidden")
    from server.settings import settings

    if settings.llm_disabled():
        return _abstain("llm_disabled")  # LOOM_LLM_PROVIDER=none: no model writes the answer
    from server.memory.domain import corpus_synthesis as cs

    try:
        async with asyncio.timeout(cs.BUDGET_S) as budget:
            return await _read_and_answer(input)
    except TimeoutError:
        if not budget.expired():  # a timeout raised inside is that call's own failure
            raise
        degradations.partial("knowledge.synthesize", "timed_out", f"{cs.BUDGET_S} s")
        return _abstain("timed_out")


async def _read_and_answer(input: KnowledgeSynthesizeInput) -> KnowledgeSynthesizeOutput:
    """The synthesis under the caller's read plan. Its proofs are kept in a publication
    group that is committed with the answer, so a synthesis cancelled at its bound serves
    nothing of a copy."""
    plan = await source_access.prepare(input.org, [input.namespace])
    with private_work() if plan.marked else nullcontext():
        try:
            with request_tail.publication_group() as publication:
                result = await _synthesize(input, plan)
                publication.commit()
                return result
        except source_corpus.LostCorpus:
            return _abstain("no_chunks")


async def _synthesize(
    input: KnowledgeSynthesizeInput, plan: source_access.ReadPlan
) -> KnowledgeSynthesizeOutput:
    from server.memory.domain import corpus_synthesis as cs
    from server.observability.budget import namespace_over_cap
    from server.settings import settings as _s

    if await namespace_over_cap(input.org, input.namespace, user_id=input.user_id):
        return _abstain("budget_capped")
    synth_model = _s.memory_ask_synth_model.strip()
    if synth_model:
        from server.llm.client import get_llm_client_for_model

        llm = get_llm_client_for_model(synth_model)
    else:
        from server.llm.client import get_llm_client

        llm = get_llm_client()
    model = str(getattr(llm, "model", "") or synth_model or "")
    # One calculation an answer: the plan for the task, cited `[knowledge.query#1]`.
    calculation: SynthesizeCalculation | None = None
    notes: list[str] = []
    if input.datasets:
        done = await _calculate(input, llm, model)
        if isinstance(done, KnowledgeSynthesizeOutput):
            return done
        calculation, note = done
        notes.append(note)
    # Read after the calculation, so one that abstains reads no document.
    proofs = None
    if plan.marked:
        from server.embedding import get_embedder

        corpus = await source_corpus.load(
            plan,
            input.namespace,
            _named(input),
            ordinary_chunks=functools.partial(served_chunks, include_hidden=input.include_hidden),
            model=get_embedder().model_name,
            include_hidden=input.include_hidden,
        )
        chunks, docs, proofs = corpus.chunks, corpus.documents, corpus.proofs
        hidden_omitted = corpus.hidden_omitted
    else:
        chunks, docs, hidden_omitted = await _corpus_chunks(input)
    generation_llm = (
        source_corpus.CheckedLLM(llm, proofs) if proofs is not None and proofs.mirrored else llm
    )
    if not chunks and calculation is None:
        return _abstain("no_chunks")
    # Masked before any model reads them, as cut out of their documents.
    chunks, code_states = await _marked(
        input.org, input.namespace, await _unclassed(input.org, input.namespace, chunks)
    )
    wins = cs.map_windows(chunks, window_chars=input.window_chars)
    truncated = len(wins) > input.max_windows
    # Which chunks a citation can name is decided over every document of the call, as the
    # windows were, so a read that `max_windows` cuts leaves it as it was.
    every = [c for w in wins for c in w.chunks]
    nameable_chunks = cs.printed_chunks(every)
    wins = wins[: input.max_windows]
    note_tokens = max(256, min(2000, input.window_chars // 12))

    # A synthesis routed from memory.ask can read another collection's documents, and a
    # mirrored copy's chunks are stored in its mirror: each call is judged by those too.
    with endpoint_posture.carrying(
        [input.namespace, *(c.stored_at[0] for w in wins for c in w.chunks if c.stored_at)]
    ):
        notes += await _map_notes(input, generation_llm, wins, note_tokens)
        answer, rounds = await _reduce(input, generation_llm, notes, note_tokens)
    if proofs is not None:
        await proofs.check()
    # A citation is read against the addresses as the prompts printed them (`_grounded`).
    by_key = {(c.source_uri, c.idx): c for w in wins for c in w.chunks}
    read: dict[tuple[str, int], tuple[str, int] | None] = {
        shown: at for shown, at in nameable_chunks.items() if at in by_key
    }
    if calculation is not None:
        read[(ap.CALCULATION_SOURCE, 1)] = None
    # Grounding reads the answer and each source whole, so it runs in a thread, off the
    # event loop.
    answer, cited, unsupported, named = await asyncio.to_thread(
        _grounded, answer, read, _sources(input, every), input.max_answer_chars
    )
    located = await _discussed(input, _located(input.namespace, by_key, named, code_states))
    from server.knowledge.app import source_publication

    source_publication.retain(proofs)
    return KnowledgeSynthesizeOutput(
        answer=answer,
        windows=len(wins),
        chunks_read=sum(len(w.chunks) for w in wins),
        documents=docs,
        reduce_rounds=rounds,
        citations=cited,
        cited_chunks=located,
        unsupported_citations=unsupported,
        truncated=truncated,
        abstain=not answer,
        abstain_reason="" if answer else "empty_answer",
        calculations=[calculation] if calculation is not None else [],
        model=model,
        hidden_omitted=hidden_omitted,
    )


def _named(input: KnowledgeSynthesizeInput) -> list[str]:
    """The addresses the call names, each once, in the order first named: an address
    named again is read once, so its chunks stand in one place of the windows and
    `documents` and `chunks_read` count it once."""
    return list(dict.fromkeys(input.source_uris))


def _sources(input: KnowledgeSynthesizeInput, chunks: list[CorpusChunk]) -> set[str]:
    """The sources a bracket of the answer can name a document of the call by, read by
    the kept windows or not: each address the call names (`_named`), which is the stored
    address of every chunk of `chunks` and of a document that served none, and each
    chunk's address as its prompt printed it. The calculation's source too, run or not:
    a bracket that reads as its citation is no more prose than one that reads as a
    document's."""
    return {ap.CALCULATION_SOURCE, *_named(input), *(c.printed for c in chunks)}


def _grounded(
    answer: str, read: ReadChunks, sources: set[str], max_chars: int
) -> tuple[str, list[str], list[str], list[tuple[str, int]]]:
    """`answer` grounded (`corpus_synthesis.ground_citations`): it keeps its citations
    of chunks read, a bracket that reads as one written as that citation, and holds no
    other bracket that reads as a citation. `sources` are the sources of the call
    (`_sources`) beside those of `read`: by them a bracket written with blanks between
    an item's parts is told from prose, and a source that reads as two documents of
    the call names neither in a bracket that only reads as a citation, one in
    full-width brackets too. Each kept citation is then written by its document's
    address as stored (`corpus_synthesis.stored_citations`) and the answer cut to
    `max_chars`. Returned with the citations it keeps, in that form; what was removed,
    as the model wrote it; and the chunks the kept ones name. Grounded before the cut,
    so what is removed takes no room, and written by the stored addresses before it
    too, so the bound holds for what is returned; a kept citation the cut halves is no
    longer one, so the kept ones are read again from what is returned. That read takes
    no `sources`: the cut adds no bracket, and every bracket it leaves was judged with
    them. Punctuation or list markers left by what was removed are no answer, and
    neither is one that still changes on the last pass that grounds it
    (`corpus_synthesis.ground_citations` returns it empty)."""
    from server.memory.domain import corpus_synthesis as cs

    answer, cited, unsupported = cs.ground_citations(answer, read, sources)
    answer, cited, stored = cs.stored_citations(answer, cited, read)
    if len(answer) > max_chars:
        answer = answer[:max_chars].rstrip() + "…"
        cited = cs.ground_citations(answer, stored)[1]
    if not any(ch.isalnum() for ch in answer):
        answer = ""
    return answer, cited, unsupported, cs.cited_chunks(cited, stored)


async def _map_notes(
    input: KnowledgeSynthesizeInput, llm: Any, wins: list[Any], note_tokens: int
) -> list[str]:
    from server.memory.domain import corpus_synthesis as cs

    set_query_tag("knowledge.synthesize.map")

    async def map_one(window: cs.Window) -> str:
        with llm_stage("knowledge_synthesize_map"):
            result = await llm.complete(
                cs.MAP_SYSTEM, cs.map_prompt(input.task, window), max_tokens=note_tokens
            )
        return (getattr(result, "text", "") or "").strip()

    tasks = [asyncio.create_task(map_one(window)) for window in wins]
    try:
        return [note for note in await asyncio.gather(*tasks) if note]
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _reduce(
    input: KnowledgeSynthesizeInput, llm: Any, notes: list[str], note_tokens: int
) -> tuple[str, int]:
    """The notes folded into the answer, in as many rounds as they need (at most
    nine; past them the best notes so far are the answer), and the rounds. The batches
    of a round are folded together, and their merged notes keep the batches' order."""
    from server.memory.domain import corpus_synthesis as cs

    async def merge(batch: list[str]) -> str:
        with llm_stage("knowledge_synthesize_reduce"):
            res = await llm.complete(
                cs.REDUCE_SYSTEM,
                cs.reduce_prompt(input.task, batch, final=False),
                max_tokens=note_tokens,
            )
        return (getattr(res, "text", "") or "").strip()

    rounds = 0
    answer_tokens = max(128, min(4000, input.max_answer_chars // 4 + 32))
    while True:
        batches = cs.fold(notes, limit_chars=input.window_chars)
        rounds += 1
        if len(batches) == 1:
            with llm_stage("knowledge_synthesize_reduce"):
                res = await llm.complete(
                    cs.REDUCE_SYSTEM,
                    cs.reduce_prompt(input.task, batches[0], final=True),
                    max_tokens=answer_tokens,
                )
            answer = (getattr(res, "text", "") or "").strip()
            break
        merged = await gather_or_cancel(*(merge(b) for b in batches))
        notes = [n for n in merged if n] or [""]
        if rounds > 8:  # pathological: give the best we have
            answer = "\n\n".join(notes)
            break
    return answer, rounds


def _abstain(reason: str, clarification: str = "", model: str = "") -> KnowledgeSynthesizeOutput:
    """An abstention; `model` names the LLM only when one was called."""
    return KnowledgeSynthesizeOutput(
        answer="",
        windows=0,
        chunks_read=0,
        documents=0,
        reduce_rounds=0,
        abstain=True,
        abstain_reason=reason,
        clarification=clarification,
        model=model,
    )


async def _schemas(
    input: KnowledgeSynthesizeInput,
) -> list[dict[str, Any]] | KnowledgeSynthesizeOutput:
    """Each named dataset's alias, name, row count and stored columns, or the
    abstention when one's schema needs a person's answer. A dataset that is not
    live is not found, as knowledge.query answers."""
    out = []
    for d in input.datasets:
        source_uri, dataset_id = dataset_slot(d)
        got = await handle_knowledge_dataset_get(
            KnowledgeDatasetGetInput(
                org=input.org,
                namespace=input.namespace,
                source_uri=source_uri,
                dataset_id=dataset_id,
            )
        )
        found = next((x for x in got.datasets if x.dataset_id == dataset_id), None)
        if found is None:
            raise NotFoundError(f"no live dataset {dataset_id!r} of {source_uri!r}")
        if found.schema_state == "needs_clarification":
            asks = ds.asks([c.model_dump() for c in found.clarifications])
            return _abstain(
                "needs_clarification",
                f"dataset {d.alias!r} needs its schema answered ({asks}):"
                " knowledge.dataset_approve",
            )
        out.append(
            {
                "alias": d.alias,
                "name": found.name,
                "row_count": found.row_count,
                "columns": [{"name": c.name, "type": c.type} for c in found.columns if c.stored],
            }
        )
    return out


async def _calculate(
    input: KnowledgeSynthesizeInput, llm: Any, model: str
) -> tuple[SynthesizeCalculation, str] | KnowledgeSynthesizeOutput:
    """One plan the model proposes from the task and the datasets' schemas, run
    by knowledge.query, which checks it against them, with its note for the
    reduce; a refused plan is proposed again once, with why. Or the abstention:
    the schema needs an answer, the model would need to ask first, or no plan
    it proposed held. Once the datasets resolve, so one the caller cannot read is not
    found, and before any model reads, refused as knowledge.query refuses it over
    datasets whose items hold values of a field class the caller does not read."""
    schemas = await _schemas(input)
    if isinstance(schemas, KnowledgeSynthesizeOutput):
        return schemas
    await field_masking.refuse_classed_items(
        input.org,
        [(input.namespace, dataset_slot(d)[0]) for d in input.datasets],
        "knowledge.synthesize",
    )
    refused = last = ""
    for _ in range(_PLAN_TRIES):
        with llm_stage("knowledge_synthesize_plan"):
            res = await llm.complete(
                ap.PLAN_SYSTEM,
                ap.plan_prompt(input.task, schemas, refused, last),
                max_tokens=llm_max_tokens("knowledge_synthesize_plan"),
            )
        last = getattr(res, "text", "") or ""
        proposal = ap.read_proposal(last)
        if proposal.ask:
            return _abstain("ambiguous", ap.cut(proposal.ask, ap.MAX_REASON_CHARS), model)
        if proposal.plan is None:
            refused = proposal.unreadable
            continue
        unknown = _unknown_keys(KnowledgeQueryInput, proposal.plan)
        if unknown:
            refused = f"unknown fields {', '.join(unknown)}; use only the fields listed"
            continue
        try:
            query = KnowledgeQueryInput(
                org=input.org, namespace=input.namespace, datasets=input.datasets, **proposal.plan
            )
            out = await handle_knowledge_query(query)
        except (pydantic.ValidationError, ValidationError) as e:
            refused = _why(e)
            continue
        calculation = SynthesizeCalculation(
            citation=f"{ap.CALCULATION_SOURCE}#1", **out.model_dump()
        )
        return calculation, _evidence(input, query, calculation)
    return _abstain("invalid_plan", ap.cut(refused, ap.MAX_REASON_CHARS), model)


def _unknown_keys(model: type[pydantic.BaseModel], data: Any, path: str = "") -> list[str]:
    """The keys of `data` its model, or a model nested in it, does not declare. The
    models ignore an unknown key, so a misnamed field (`filters` for `where`, `period`
    for `bucket`) would vanish and the plan run without it: a count of every row
    cited as the count asked for."""
    if not isinstance(data, dict):
        return []
    found = []
    for key, value in data.items():
        field = model.model_fields.get(key)
        if field is None:
            found.append(f"{path}{key}")
            continue
        nested = _model_in(field.annotation)
        if nested is None:
            continue
        items = value if isinstance(value, list) else [value]
        for i, item in enumerate(items):
            where = f"{path}{key}.{i}." if isinstance(value, list) else f"{path}{key}."
            found += _unknown_keys(nested, item, where)
    return found


def _model_in(annotation: Any) -> type[pydantic.BaseModel] | None:
    """The model a field holds, alone, in a list or as an optional."""
    if isinstance(annotation, type) and issubclass(annotation, pydantic.BaseModel):
        return annotation
    for arg in get_args(annotation):
        found = _model_in(arg)
        if found is not None:
            return found
    return None


def _why(e: Exception) -> str:
    """A refused plan's reason, to hand back to the model (cut to MAX_REASON_CHARS
    where it is used)."""
    if isinstance(e, pydantic.ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()
        )
    return str(e)


def _evidence(
    input: KnowledgeSynthesizeInput, query: KnowledgeQueryInput, c: SynthesizeCalculation
) -> str:
    return ap.evidence(
        1,
        # The plan less every field left at its default: what was asked for, not a
        # page of empty filters.
        query.model_dump(exclude={"org", "namespace", "datasets"}, exclude_defaults=True),
        [col.model_dump() for col in c.columns],
        c.rows,
        truncated=c.truncated,
        incomplete=c.incomplete,
        max_chars=input.window_chars // 2,  # half a window: room for the documents' notes
    )


def _located(
    namespace: str,
    by_key: dict[tuple[str, int], CorpusChunk],
    chunks: list[tuple[str, int]],
    code_states: Mapping[tuple[str, int], SectionCodeState],
) -> list[_CitedChunk]:
    """Each cited chunk with the revision it was written as, its locator, as read, and
    the state of the code its section describes; and, off the wire, its place in the
    document stored in `namespace` (a mirrored copy's in its mirror), which places its
    `discussion`."""
    located = []
    for uri, idx in chunks:
        chunk = by_key[(uri, idx)]
        out = _CitedChunk(
            source_uri=uri,
            chunk_idx=idx,
            revision=chunk.revision,
            locator=chunk.locator,
            code_state=code_states.get((uri, idx), ""),
        )
        stored_ns, stored_uri = chunk.stored_at or (namespace, uri)
        out._cited = CitedSpan(
            namespace=stored_ns,
            source_uri=stored_uri,
            revision=chunk.revision,
            doc_start=chunk.char_start,
            doc_end=chunk.char_end,
            narrow=None,
            base=0,
            limit=None,
            kind=None,
            title="",
            source_link=None,
            item_time=None,
            link_source=None,  # with no kind, `_with_row` sets it from the document's row
        )
        located.append(out)
    return located


async def _discussed(
    input: KnowledgeSynthesizeInput, located: list[_CitedChunk]
) -> list[_CitedChunk]:
    """`located` with the `discussion` of each cited chunk of a meeting or chat
    (`discussion_hits.attach_discussion`), its reads tagged as their own stage: the map
    stage's tag is still the task's; then each masked as it is served
    (`field_masking.mask_cited_chunks`)."""
    with query_tag("knowledge.synthesize.discussion"):
        await discussion_hits.attach_discussion(
            input.org, located, include_turns=input.include_turns
        )
    await field_masking.mask_cited_chunks(input.org, located)
    return located


async def _unclassed(org: str, namespace: str, chunks: list[CorpusChunk]) -> list[CorpusChunk]:
    """`chunks` with the values of the classed fields the caller does not read masked in
    their text (`field_masking`), before any model reads it, so no note or answer quotes
    one. A chunk is cut out of its document, so it may begin or end inside a value. A
    mirrored copy's chunk is masked under its mirror row."""
    texts = await field_masking.mask_texts(
        org,
        [(c.stored_at or (namespace, c.source_uri), (c.text,)) for c in chunks],
        "synthesize",
        cut=Cut.BOTH,
    )
    return [
        c if text is c.text else replace(c, text=text)
        for c, (text,) in zip(chunks, texts, strict=True)
    ]


async def _marked(
    org: str, namespace: str, chunks: list[CorpusChunk]
) -> tuple[list[CorpusChunk], dict[tuple[str, int], SectionCodeState]]:
    """`chunks` with the first chunk of each section a demoting mark ranks lower led by
    the line that says what changed (`mark_notes.synth_stale_line`), so the model reads
    the section as possibly stale; and each chunk's code state ('' for a section that
    tracks no code, `unknown` for every chunk when the marks could not be read). A
    document's row and marks are read where it is stored: a mirrored copy's at its
    mirror row. A mark's note may quote its document, so the line is masked as the
    document's whole texts are (`field_masking`): `chunks` were masked as cut ones."""
    keys = sorted({c.stored_at or (namespace, c.source_uri) for c in chunks})
    try:
        rows, page = await asyncio.gather(
            hit_documents.page_rows(org, keys), marks_read.marks_for(org, keys)
        )
    except Exception as e:  # noqa: BLE001 — a failed marks read leaves the windows unmarked, never fails the call
        degradations.partial("knowledge.synthesize", "marks_unread", error_summary(e))
        return chunks, {(c.source_uri, c.idx): "unknown" for c in chunks}
    live = {(r["namespace"], r["source_uri"]): r for r in rows}
    served = marks_read.served(page)
    states: dict[tuple[str, int], SectionCodeState] = {}
    led: dict[tuple[str, tuple[str, ...]], tuple[int, str]] = {}  # section -> (chunk, line)
    for i, c in enumerate(chunks):
        key = c.stored_at or (namespace, c.source_uri)
        row, doc = live.get(key), served.get(key)
        if row is None or doc is None:
            continue
        view = marks_read.section_view(
            doc, c.section_path, live_sha256=row["content_sha256"], live_version=row["version"]
        )
        states[(c.source_uri, c.idx)] = (
            "" if view.code_state == "not_applicable" else view.code_state
        )
        stale = next((m for m in view.marks if m.demotes), None)
        if stale is not None and (c.source_uri, c.section_path) not in led:
            led[(c.source_uri, c.section_path)] = (i, mark_notes.synth_stale_line(stale))
    leads = list(led.values())
    lines = await field_masking.mask_texts(
        org,
        [(chunks[i].stored_at or (namespace, chunks[i].source_uri), (line,)) for i, line in leads],
        "synthesize",
    )
    out = list(chunks)
    for (i, _), (line,) in zip(leads, lines, strict=True):
        out[i] = replace(chunks[i], text=f"{line}\n{chunks[i].text}")
    return out, states


async def _corpus_chunks(
    input: KnowledgeSynthesizeInput,
) -> tuple[list[CorpusChunk], int, int]:
    """Every served chunk of the named documents (`_named`), in document order, how many
    of the documents had any, and how many chunks the original hid were left out."""
    chunks: list[CorpusChunk] = []
    docs = omitted = 0
    for uri in _named(input):
        doc_chunks, left_out = await served_chunks(
            input.org, input.namespace, uri, include_hidden=input.include_hidden
        )
        omitted += left_out
        if doc_chunks:
            docs += 1
        chunks.extend(doc_chunks)
    return chunks, docs, omitted
