"""Whether a content namespace's vectors of record and their sign codes keep a document
search's nearest windows: the gate a BEIR corpus's real vectors pass at a width before
content shards store it (docs/architecture/content-shards.md#vectors-of-record).

`beir_knowledge.py --sign-codes DIMS` runs it with no server, on the windows and vectors
`--prefix-dims` embeds (`prefix_dims.windows`, `prefix_dims.embed`): nothing is embedded
when `--vectors` holds them already. Each window's vector is cut to its renormalised
DIMS-prefix and stored as a writer stores it (`content_vectors.int8_of`, `sign_code`);
each question is cut the same way. Two recall@10 figures, averaged over the questions:

- int8: the exact int8 scan's top 10 against the exact float top 10 at the prefix. It
  passes at `INT8_FLOOR` or above, 0.005 below the 0.991-0.994 measured on 16k-380k
  chunks: a scan closer to the float one passes too.
- codes: the windows with the best `code_scores` of the question's 4-bit levels against
  their sign codes, the top `CANDIDATES`, rescored by int8, against the exact int8 top 10.
  It passes at `CODES_FLOOR` or above. The top `NARROW` is reported beside it, the depth
  the vector leg's first round rescores.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from bench import prefix_dims
from server.embedding.embedder import Embedder
from server.knowledge.domain import content_vectors as cv

K = 10
CANDIDATES = 1000
NARROW = 200
INT8_FLOOR = 0.986
CODES_FLOOR = 0.995


def _recall(found: Sequence[int], truth: Sequence[int]) -> float:
    return len(set(found) & set(truth)) / len(truth)


def measure(windows: np.ndarray, questions: np.ndarray, dims: int) -> dict[str, float]:
    """The mean recall@10 of the int8 scan against the float scan, and of the code
    candidates rescored by int8 at `CANDIDATES` and `NARROW` against the int8 scan, over
    `questions` (one vector a row) and `windows` cut to their `dims`-prefix."""
    docs = prefix_dims.unit_prefix(windows, dims)
    asked = prefix_dims.unit_prefix(questions, dims)
    stored = [cv.int8_of(d) for d in docs]
    # The int8 values as float32, exactly: `dot` then converts nothing per question.
    values = np.stack([s.values for s in stored]).astype(np.float32)
    scales = np.array([s.scale for s in stored], dtype=np.float32)
    codes = np.array([cv.sign_code(s.values) for s in stored], dtype=np.uint64)
    int8: list[float] = []
    wide: list[float] = []
    narrow: list[float] = []
    for q in asked:
        exact = [int(i) for i in np.argsort(-(docs @ q), kind="stable")[:K]]
        truth = cv.exact_int8_top_k(q, values, scales, K)
        order = np.argsort(-cv.code_scores(codes, cv.query_levels(q)), kind="stable")
        int8.append(_recall(truth, exact))
        for depth, out in ((CANDIDATES, wide), (NARROW, narrow)):
            picked = order[:depth]
            best = cv.exact_int8_top_k(q, values[picked], scales[picked], K)
            out.append(_recall([int(picked[i]) for i in best], truth))
    return {
        "int8_recall_at_10": round(float(np.mean(int8)), 4),
        f"codes_{CANDIDATES}_recall_at_10": round(float(np.mean(wide)), 4),
        f"codes_{NARROW}_recall_at_10": round(float(np.mean(narrow)), 4),
    }


def passed(metrics: Mapping[str, float]) -> bool:
    return (
        metrics["int8_recall_at_10"] >= INT8_FLOOR
        and metrics[f"codes_{CANDIDATES}_recall_at_10"] >= CODES_FLOOR
    )


def report(
    embedder: Embedder,
    docs: Sequence[Mapping[str, Any]],
    questions: Sequence[str],
    dims: int,
    store: Path | None,
    instrument: Mapping[str, Any],
) -> dict[str, Any]:
    """The gate's report on `docs`' windows and `questions` at `embedder`'s `dims`-prefix,
    the vectors kept in `store` as `prefix_dims.embed` keeps them. Refuses a fake embedder
    and a prefix wider than the model, before anything is embedded."""
    model = embedder.model_name
    if not model or model.startswith("fake"):
        raise SystemExit(f"embedding model {model!r} is unknown or fake: no numbers")
    if not 0 < dims <= embedder.dim:
        raise SystemExit(f"--sign-codes {dims} is wider than {model}'s {embedder.dim} dims")
    found = prefix_dims.windows(docs, embedder)
    vecs, asked = prefix_dims.embed(embedder, [w["input"] for w in found], questions, store)
    metrics = measure(vecs, asked, dims)
    return {
        "instrument": {
            **instrument,
            "embedding_model": model,
            "embedding_dim": int(vecs.shape[1]),
            "chunks": len(found),
            "questions": len(questions),
        },
        "params": {"dims": dims, "candidates": CANDIDATES, "narrow": NARROW},
        "gate": {"int8_floor": INT8_FLOOR, "codes_floor": CODES_FLOOR},
        "metrics": metrics,
        "passed": passed(metrics),
    }


def finish(found: dict[str, Any], out: Path | None) -> int:
    """Write the report to `out` and print it; 0 only when it passes."""
    if out:
        out.write_text(json.dumps(found, indent=1) + "\n")
    print(json.dumps(found, indent=1))
    return 0 if found["passed"] else 1
