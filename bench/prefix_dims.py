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
`retrieval_gate.py <full> <prefix> --arm-field dims` judges it: per class on nDCG@10, at
its -3-point non-inferiority margin, unresolved under 300 queries (`finish`). The vectors
are kept under `--vectors` (git-ignored), named by the model, its width and the texts, so
another width or a second run embeds nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from bench.retrieval_gate import gate
from server.clients._http import aclose
from server.core.token_counter import TokenCounter
from server.embedding.embedder import Embedder
from server.knowledge.app.writes import chunk_text, embedding_texts
from server.knowledge.domain.chunking import TextShape
from server.llm import customer
from server.observability import cost_accumulator

VECTORS = Path(__file__).parent / "datasets" / "vectors"  # git-ignored
ARM = "dims"  # the `params` key an arm's report names its width under
BATCH = 1000  # window inputs per `embed_many` call
CONCURRENT = 4  # `embed_many` calls in flight; questions go 8 to 1 of them
QUESTION_BLOCK = 256  # questions scored per matrix product


def windows(docs: Sequence[Mapping[str, Any]], counter: TokenCounter) -> list[dict[str, str]]:
    """Each document's windows as a write cuts plain text (`chunk_text` in `counter`'s
    tokens, the title and description in each window's context), in document order: its
    `source_uri`, the window's text (`content`) and its embedding input (`input`)."""
    out = []
    for doc in docs:
        shape = TextShape(
            title=doc.get("title", ""),
            description=doc.get("description", ""),
            name=doc["source_uri"],
        )
        chunks = chunk_text(doc["content"], shape=shape, counter=counter)
        for chunk, text in zip(chunks, embedding_texts(chunks), strict=True):
            out.append({"source_uri": doc["source_uri"], "content": chunk.text, "input": text})
    return out


def _stored(store: Path, embedder: Embedder, kind: str, texts: Sequence[str]) -> Path:
    key = json.dumps([embedder.model_name, embedder.dim, kind, list(texts)])
    return store / f"{kind}-{hashlib.sha256(key.encode()).hexdigest()[:16]}.npy"


async def _documents(embedder: Embedder, texts: list[str]) -> np.ndarray:
    slots = asyncio.Semaphore(CONCURRENT)

    async def one(start: int) -> np.ndarray:
        async with slots:
            # float32 at once: a corpus's vectors as Python floats would take gigabytes
            vecs = np.asarray(await embedder.embed_many(texts[start : start + BATCH]), np.float32)
            print(f"embedded windows {start}-{start + len(vecs)} of {len(texts)}", file=sys.stderr)
            return vecs

    return np.concatenate(await asyncio.gather(*(one(i) for i in range(0, len(texts), BATCH))))


async def _questions(embedder: Embedder, texts: list[str]) -> np.ndarray:
    """Each question as a search embeds its query (`embed`), not as a document."""
    slots = asyncio.Semaphore(2 * CONCURRENT)

    async def one(text: str) -> list[float]:
        async with slots:
            return await embedder.embed(text)

    return np.asarray(await asyncio.gather(*(one(t) for t in texts)), dtype=np.float32)


def embed(
    embedder: Embedder, documents: Sequence[str], questions: Sequence[str], store: Path
) -> tuple[np.ndarray, np.ndarray]:
    """(the vectors of `documents`, those of `questions`) as float32 rows, each set read
    from `store` when a run already embedded those texts with this model and width, else
    embedded, as the deployment's own calls, and kept there. Prints the tokens the
    provider billed and their price in Loom's table."""
    wanted = [
        (_stored(store, embedder, "documents", documents), _documents, list(documents)),
        (_stored(store, embedder, "questions", questions), _questions, list(questions)),
    ]

    async def run() -> list[np.ndarray]:
        out = []
        with customer.system(), cost_accumulator.isolated_op() as spent:
            try:
                for path, embed_all, texts in wanted:
                    if not path.exists():
                        store.mkdir(parents=True, exist_ok=True)
                        np.save(path, await embed_all(embedder, texts))
                    out.append(np.load(path))
            finally:
                await aclose()  # the shared client is bound to this event loop
        print(f"billed {spent.embed_tokens} tokens, ${spent.cost_usd:.4f}", file=sys.stderr)
        return out

    docs, asked = asyncio.run(run())
    return docs, asked


def unit_prefix(vecs: np.ndarray, dims: int) -> np.ndarray:
    """The first `dims` coordinates of each row, renormalised to unit length as `project`
    cuts one vector; a row whose head is zero stays zero."""
    head = np.array(vecs[:, :dims], dtype=np.float32)
    norms = np.linalg.norm(head, axis=1, keepdims=True)
    return np.divide(head, norms, out=np.zeros_like(head), where=norms > 0)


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
    """The windows a corpus was cut into, the model and its full width, and for each width
    (the full one first, then the prefix) each question's nearest windows."""

    windows: int
    model: str
    full: int
    hits: dict[int, list[list[dict[str, str]]]]


def rank_both(
    embedder: Embedder,
    docs: Sequence[Mapping[str, Any]],
    questions: Sequence[str],
    dims: int,
    depth: int,
    store: Path,
) -> Ranked:
    """Each question's `depth` nearest windows of `docs` at the embedder's full width and
    at its `dims`-prefix. Refuses a fake embedder, whose vectors measure word overlap, and
    a prefix not below the model's width, before anything is embedded."""
    model = embedder.model_name
    if not model or model.startswith("fake"):
        raise SystemExit(f"embedding model {model!r} is unknown or fake: no numbers")
    if not 0 < dims < embedder.dim:
        raise SystemExit(f"--prefix-dims {dims} is not below {model}'s {embedder.dim} dims")
    found = windows(docs, embedder)
    vecs, asked = embed(embedder, [w["input"] for w in found], questions, store)
    full = vecs.shape[1]
    hits = {
        width: [[found[i] for i in order] for order in rank(asked, vecs, width, depth)]
        for width in (full, dims)
    }
    return Ranked(len(found), model, full, hits)


def _arm_path(out: Path, width: int) -> Path:
    """`out` with the width before its suffix: `toy.json` → `toy.1024.json`."""
    return out.with_suffix(f".{width}{out.suffix}")


def finish(full: dict[str, Any], prefix: dict[str, Any], out: Path | None) -> int:
    """Write each arm's report beside `out` (`toy.3072.json`, `toy.1024.json`) and print
    the prefix arm's verdict against the full width's per class; 0 only when every class
    passes, as `retrieval_gate.py` exits."""
    for report in (full, prefix):
        if out:
            _arm_path(out, report["params"][ARM]).write_text(json.dumps(report, indent=1) + "\n")
        print(json.dumps({"params": report["params"], "metrics": report.get("metrics")}))
    verdicts = gate(full, prefix, arm_field=ARM)
    print(f"arm: {ARM} {full['params'][ARM]} -> {prefix['params'][ARM]}, ndcg@10 at -3 points")
    for verdict in verdicts:
        print(verdict.line())
    allowed = bool(verdicts) and all(v.verdict == "pass" for v in verdicts)
    print(f"prefix width: {'allowed' if allowed else 'not allowed'}")
    return 0 if allowed else 1
