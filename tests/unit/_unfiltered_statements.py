"""The candidate statements an unfiltered content search builds, over a few scopes, and
their snapshot (tests/fixtures/content_candidate_statements.json). A filtered search's
narrowing must leave them as they are: H1's latency, answer and filtered-rows legs measure
this path.

    python tests/unit/_unfiltered_statements.py   # rewrite the snapshot

Write it only for a change meant to alter the unfiltered statement, and say why in the
change."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))  # run as a file, this checkout's server before an installed one

import numpy as np  # noqa: E402

from server.knowledge.domain.access_groups import AccessScope, HeadTerms  # noqa: E402
from server.knowledge.domain.content_glossary import Synonyms  # noqa: E402
from server.knowledge.domain.content_postings import PairRead, TermRead  # noqa: E402
from server.knowledge.domain.vector_lists import Candidate, Slice  # noqa: E402
from server.knowledge.store import content_search as store  # noqa: E402
from server.knowledge.store import vector_codes  # noqa: E402

SNAPSHOT = ROOT / "tests" / "fixtures" / "content_candidate_statements.json"
ORG, NS, OTHER = 7, 11, 12
ANA = b"A" * 16


def _scope() -> AccessScope:
    withheld = HeadTerms(copy_sources=frozenset({str(uuid.UUID(int=5))}))
    return AccessScope(frozenset({ANA}), {NS: HeadTerms(), OTHER: withheld}, frozenset({NS}))


def cases() -> dict[str, tuple[str, dict[str, Any], dict[str, Any]]]:
    """Each case's statement, values and settings as `candidate_sql` builds them."""
    rng = np.random.default_rng(11)
    queries = {"m": vector_codes.leg_query(rng.normal(size=16).astype(np.float32))}
    slices = [Slice(NS, "m", 4), Slice(OTHER, "m", 0)]
    reads = [
        TermRead(NS, 101),
        TermRead(OTHER, 101),
        TermRead(NS, 202, level=3, key=2**60),
        TermRead(OTHER, 202, level=2, key=2**62),
        TermRead(NS, 303, limit=40),
    ]
    idfs = {101: 1.5, 202: 0.75, 303: 2.25}
    base: dict[str, Any] = {
        "org_id": ORG,
        "ns_ids": [NS, OTHER],
        "slices": slices,
        "queries": queries,
        "scope": _scope(),
        "reads": reads,
        "idfs": idfs,
        "avgdl": 12.5,
        "keep": 64,
        "lexical": 800,
        "coarse": 32,
    }
    pairs = {
        "pair_reads": [PairRead(NS, 909, 50)],
        "rarer_idfs": {909: 2.25},
        "n": 4000,
        "pair_chunks": {909: 1200},
    }
    synonyms = Synonyms(
        words=(101,),
        names=((404, 505),),
        sought=(("x y", (404, 505)),),
        plain=(101, 202),
        scored=(101, 202),
    )
    after = Candidate(1, NS, "m", bytes(range(16)), 99, 2, 17)
    built = {
        "both_legs": base,
        "pairs": {**base, **pairs},
        "glossary": {**base, "synonyms": synonyms, "room": 20},
        "follow_up": {**base, "after": after},
        "org_lists": {**base, "org_lists": [3, 9]},
        "owned": {**base, "owned": {NS: (2**62, 2**63)}, "shown": [uuid.UUID(int=8)]},
        "lexical_only": {**base, "slices": []},
    }
    out = {}
    for name, kw in built.items():
        args = [kw.pop(k) for k in ("org_id", "ns_ids", "slices", "queries", "scope", "reads")]
        args += [kw.pop("idfs"), kw.pop("avgdl")]
        out[name] = store.candidate_sql(*args, **dict(kw))
    return out


def _plain(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(type(value))


def rendered() -> dict[str, Any]:
    """`cases` as the snapshot holds them."""
    found = {
        name: {"sql": sql, "params": params, "settings": sent}
        for name, (sql, params, sent) in cases().items()
    }
    return json.loads(json.dumps(found, default=_plain))


if __name__ == "__main__":
    SNAPSHOT.write_text(json.dumps(rendered(), indent=1, sort_keys=True) + "\n")
    print(f"wrote {SNAPSHOT.relative_to(ROOT)}")
