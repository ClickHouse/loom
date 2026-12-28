"""Whether document search at the renormalised prefix of an embedding model's vectors
answers as well as search at their full width: the width a vector of record can keep.

`beir_knowledge.py --prefix-dims DIMS` and `knowledge_retrieval.py --prefix-dims DIMS` run
it with no server. Each document is cut into the windows a write cuts it into
(`windows`), each window's embedding input and each question are embedded once by the
configured embedder (`LOOM_EMBEDDING_MODEL`) at its full width, and each question ranks
every window twice by an exact cosine scan (`rank`): over the full vectors, and over their
first DIMS coordinates renormalised, as `server.core.vectors.prefix.project` cuts a
vector. The two arms share the windows, the vectors and the scan and differ in the width
alone: no lexical leg, no reranker, no approximate index.

Each arm is a report in its harness's `--out` shape whose `params` name its width
(`{"dims": 3072}`), and the prefix arm is judged against the full width as
`retrieval_gate.py <full> <prefix> --arm-field dims` judges it: per class, at its
non-inferiority margin, unresolved below its query count (`finish`). The vectors are kept
under `--vectors` (git-ignored), each batch of windows and each question set named by the
model, its width and the texts, so another width or a second run embeds nothing, and a run
stopped part way embeds again only the batches it had not kept.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from bench.retrieval_gate import gate, print_verdicts
from server.clients._http import aclose
from server.core.token_counter import TokenCounter
from server.embedding.embedder import Embedder
from server.knowledge.api.models_knowledge import _KnowledgeBulkEntry
from server.llm import customer
from server.observability import cost_accumulator

VECTORS = Path(__file__).parent / "datasets" / "vectors"  # git-ignored
ARM = "dims"  # the `params` key an arm's report names its width under
BATCH = 1000  # window inputs per `embed_many` call, each batch kept apart
CONCURRENT = 4  # `embed_many` calls in flight; single-question `embed` calls run 2x this many
QUESTION_BLOCK = 256  # questions scored per matrix product
# The flags that only shape a run against a server: a --prefix-dims run refuses them.
SERVER_FLAGS = ("param", "op", "setting", "phase", "namespace")


def refuse_server_flags(ap: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exit with a usage error naming each of `SERVER_FLAGS` the command line set, which a
    --prefix-dims run would otherwise ignore."""
    given = [f"--{name}" for name in SERVER_FLAGS if getattr(args, name) != ap.get_default(name)]
    if given:
        ap.error(f"--prefix-dims asks no server, so {', '.join(given)} would be ignored")


def windows(docs: Sequence[Mapping[str, Any]], counter: TokenCounter) -> list[dict[str, str]]:
    """Each document's windows as a first `knowledge.bulk_add` of it cuts them
    (`chunk_text` in `counter`'s tokens, by the shape `writes.shape_of` gives the entry),
    in document order: its `source_uri`, the window's text (`content`) and its embedding
    input (`input`). A first write has no stored turns to snap to, so a discussion is cut
    by its kind alone, here as there."""
    # here, not at the top: the write path takes seconds to import, which a harness's
    # server run, importing this module, never needs
    from server.knowledge.app.writes import chunk_text, embedding_texts, shape_of

    out = []
    for doc in docs:
        entry = _KnowledgeBulkEntry.model_validate(doc)
        chunks = chunk_text(entry.content, shape=shape_of(entry, None), counter=counter)
        for chunk, text in zip(chunks, embedding_texts(chunks), strict=True):
            out.append({"source_uri": entry.source_uri, "content": chunk.text, "input": text})
    return out


def _stored(store: Path, embedder: Embedder, kind: str, texts: Sequence[str]) -> Path:
    key = json.dumps([embedder.model_name, embedder.dim, kind, list(texts)])
    return store / f"{kind}-{hashlib.sha256(key.encode()).hexdigest()[:16]}.npy"


def _save(path: Path, vecs: np.ndarray) -> None:
    """Write `vecs` to a temporary file of this writer's own beside `path`, then move it
    onto `path`: a run killed mid-write leaves no truncated file for the next run to read,
    and two runs that keep the same batch never write into one file."""
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
        try:
            np.save(f, vecs)
        except BaseException:
            os.unlink(f.name)  # a write cut short leaves nothing behind
            raise
    os.replace(f.name, path)


async def _documents(embedder: Embedder, texts: list[str], store: Path) -> np.ndarray:
    """Each batch of `texts` read from `store`, or embedded and kept there, so a run
    stopped part way pays only for the batches it had not kept."""
    slots = asyncio.Semaphore(CONCURRENT)

    async def one(start: int) -> np.ndarray:
        batch = texts[start : start + BATCH]
        path = _stored(store, embedder, "documents", batch)
        if not path.exists():
            async with slots:
                # float32 at once: a corpus's vectors as Python floats would take gigabytes
                vecs = np.asarray(await embedder.embed_many(batch), np.float32)
            _save(path, vecs)
            print(f"embedded windows {start}-{start + len(vecs)} of {len(texts)}", file=sys.stderr)
        return np.asarray(np.load(path))

    return np.concatenate(await asyncio.gather(*(one(i) for i in range(0, len(texts), BATCH))))


async def _questions(embedder: Embedder, texts: list[str], store: Path) -> np.ndarray:
    """Each question as a search embeds its query (`embed`), not as a document, read from
    `store` when a run kept these, else embedded and kept there."""
    path = _stored(store, embedder, "questions", texts)
    if not path.exists():
        slots = asyncio.Semaphore(2 * CONCURRENT)

        async def one(text: str) -> list[float]:
            async with slots:
                return await embedder.embed(text)

        _save(path, np.asarray(await asyncio.gather(*(one(t) for t in texts)), np.float32))
    return np.asarray(np.load(path))


def embed(
    embedder: Embedder,
    documents: Sequence[str],
    questions: Sequence[str],
    store: Path | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """(the vectors of `documents`, those of `questions`) as float32 rows, read from
    `store` (`VECTORS` when None) where a run already embedded those texts with this model
    and width, else embedded, as the deployment's own calls, and kept there. Prints the
    tokens the provider billed and their price in Loom's table."""
    store = store or VECTORS
    store.mkdir(parents=True, exist_ok=True)

    async def run() -> tuple[np.ndarray, np.ndarray]:
        with customer.system(), cost_accumulator.isolated_op() as spent:
            try:
                docs = await _documents(embedder, list(documents), store)
                asked = await _questions(embedder, list(questions), store)
            finally:
                await aclose()  # the shared client is bound to this event loop
        print(f"billed {spent.embed_tokens} tokens, ${spent.cost_usd:.4f}", file=sys.stderr)
        return docs, asked

    return asyncio.run(run())


def unit_prefix(vecs: np.ndarray, dims: int) -> np.ndarray:
    """The first `dims` coordinates of each row, renormalised to unit length as `project`
    cuts one vector; a row whose head is zero stays zero."""
    head = np.array(vecs[:, :dims], dtype=np.float32)
    norms = np.linalg.norm(head, axis=1, keepdims=True)
    return np.divide(head, norms, out=head, where=norms > 0)


def rank(questions: np.ndarray, windows: np.ndarray, dims: int, depth: int) -> list[list[int]]:
    """For each question, its `depth` nearest windows by cosine over the first `dims`
    coordinates of both (`unit_prefix`), nearest first: an exact scan of every window,
    equal scores in window order."""
    qs, ws = unit_prefix(questions, dims), unit_prefix(windows, dims)
    out: list[list[int]] = []
    for start in range(0, len(qs), QUESTION_BLOCK):
        scores = qs[start : start + QUESTION_BLOCK] @ ws.T
        out += np.argsort(-scores, axis=1, kind="stable")[:, :depth].tolist()
    return out


class Ranked(NamedTuple):
    """What `rank_both` found: how many windows the documents were cut into, the model and
    its full width, and each question's nearest windows at that width and at the prefix."""

    chunks: int
    model: str
    full_dims: int
    full_hits: list[list[dict[str, str]]]
    prefix_hits: list[list[dict[str, str]]]


def rank_both(
    embedder: Embedder,
    docs: Sequence[Mapping[str, Any]],
    questions: Sequence[str],
    dims: int,
    depth: int,
    store: Path | None,
) -> Ranked:
    """Each question's `depth` nearest windows of `docs` at the embedder's full width and
    at its `dims`-prefix, the vectors kept in `store` as `embed` keeps them. Refuses a
    fake embedder, whose vectors measure word overlap, and a prefix not below the model's
    width, before anything is embedded."""
    model = embedder.model_name
    if not model or model.startswith("fake"):
        raise SystemExit(f"embedding model {model!r} is unknown or fake: no numbers")
    if not 0 < dims < embedder.dim:
        raise SystemExit(f"--prefix-dims {dims} is not below {model}'s {embedder.dim} dims")
    found = windows(docs, embedder)
    vecs, asked = embed(embedder, [w["input"] for w in found], questions, store)
    full_dims = vecs.shape[1]

    def hits(width: int) -> list[list[dict[str, str]]]:
        return [[found[i] for i in order] for order in rank(asked, vecs, width, depth)]

    return Ranked(len(found), model, full_dims, hits(full_dims), hits(dims))


def _arm_path(out: Path, width: int) -> Path:
    """`out` with the width before its suffix: `toy.json` → `toy.1024.json`."""
    return out.with_suffix(f".{width}{out.suffix}")


def finish(full: dict[str, Any], prefix: dict[str, Any], out: Path | None) -> int:
    """Write each arm's report beside `out` (`toy.3072.json`, `toy.1024.json`) and print
    the prefix arm's verdict against the full width's per class as `retrieval_gate.py`
    prints it; 0 only when every class passes, as that script exits."""
    for report in (full, prefix):
        if out:
            _arm_path(out, report["params"][ARM]).write_text(json.dumps(report, indent=1) + "\n")
        print(json.dumps({"params": report["params"], "metrics": report.get("metrics")}))
    verdicts = gate(full, prefix, arm_field=ARM)
    allowed = print_verdicts(
        verdicts, f"field {ARM} {full['params'][ARM]} -> {prefix['params'][ARM]}"
    )
    return 0 if allowed else 1
