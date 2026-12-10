"""Identifiers merge only with another spelling of themselves.

String similarity scores `shard-13`/`shard-12` and `decisions.py`/`decision.py` above
the fuzzy gate, so without this gate one entity node held both and every edge of the
second landed on the first.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app.entity_resolution import (
    choose_canonical_candidate,
    resolve_entities_for_write,
)
from server.memory.domain.graph_quality import (
    canonical_entity_text,
    identifier_kind,
    identifier_mismatch,
    identity_key,
)

SHA = "3f2a9c1d4e5b6a7980c1d2e3f4a5b6c7d8e9f"


class StubCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.inserted: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        return self.rows

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None):
        assert table == "loom.entity_canonical_map"
        self.inserted.extend(rows)


def _row(mention: str, canonical: str, evidence: int = 1) -> dict[str, Any]:
    return {
        "mention_text": mention,
        "canonical_text": canonical,
        "confidence": 0.96,
        "evidence_count": evidence,
        "created_at": None,
    }


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("paymentserror", "error"),
        ("error:paymentserror", "error"),
        ("https://x.com/p q 1 f", "url"),
        ("a/server/x.py", "file"),
        ("/server/x.py", "file"),
        ("~/notes", "file"),
        ("v1.2.3", "version"),
        ("commit:abc123", "commit"),
        (SHA + "def", "commit"),
        ("ci/cd", ""),
        ("tcp/ip", ""),
        ("r/datascience", ""),
        ("node.js", "file"),
        ("socket.io", ""),
        ("example.com", ""),
        ("u.s", ""),
        ("billing service", ""),
    ],
)
def test_identifier_kind(text: str, kind: str) -> None:
    assert identifier_kind(text) == kind


def test_identity_key_drops_only_diff_prefix_leading_dots_and_trailing_slash() -> None:
    assert identity_key("a/server/x.py") == identity_key("b/server/x.py") == "server/x.py"
    assert identity_key("../server/x.py") == identity_key("/server/x.py") == "server/x.py"
    assert identity_key("docs/") == "docs"
    assert len({identity_key(t) for t in ("foo/bar.py", "foo_bar.py", "foobar.py")}) == 3


@pytest.mark.parametrize(
    ("mention", "candidate", "canonical", "strategy"),
    [
        # Main merged these above 0.95; they name different things.
        (
            "server/memory/app/decisions.py",
            "server/memory/app/decision.py",
            "server/memory/app/decisions.py",
            "self",
        ),
        ("paymentserror", "paymenterror", "paymentserror", "self"),
        ("https://example.com/a/b", "https://example.com/a/c", "https://example.com/a/b", "self"),
        ("foo/bar.py", "foo_bar.py", "foo/bar.py", "self"),
        ("release-notes-1.4.md", "release-notes-1.5.md", "release-notes-1.4.md", "self"),
        ("windows 10", "windows 1.0", "windows 10", "self"),
        ("borealis-e11", "borealis-e1", "borealis-e11", "self"),
        # Main already kept these apart.
        ("shard-13", "shard-12", "shard-13", "self"),
        ("checkpoint-0047", "checkpoint-0044", "checkpoint-0047", "self"),
        ("run-2026-03-02.log", "run-2026-03-01.log", "run-2026-03-02.log", "self"),
        ("v1.2.3", "v1.2.4", "v1.2.3", "self"),
        (f"commit:{SHA}def", f"commit:{SHA}dee", f"commit:{SHA}def", "self"),
        ("server/x.py", "server/y.py", "server/x.py", "self"),
        ("ipv4", "ipv6", "ipv4", "self"),
        ("python 3.11", "python 3.12", "python 3.11", "self"),
        # Spellings of one identifier merge at any score.
        ("a/server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        ("/server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        ("./server/x.py", "server/x.py", "server/x.py", "fuzzy"),
        # Plain names keep merging as before.
        ("billing-service", "billing service", "billing service", "fuzzy"),
        ("Billing_Service", "billing service", "billing service", "fuzzy"),
        ("white water rafting", "whitewater rafting", "whitewater rafting", "fuzzy"),
        ("naomi aldermann", "naomi alderman", "naomi alderman", "fuzzy"),
        ("ci/cd", "ci-cd", "ci-cd", "fuzzy"),
        # A name cut at a length cap is the same file; a longer number is not.
        (
            "/home/dev/project/src/widget.test.m",
            "/home/dev/project/src/widget.test.mjs",
            "/home/dev/project/src/widget.test.mjs",
            "fuzzy",
        ),
        ("/srv/data/cella", "/srv/data/cellar", "/srv/data/cellar", "fuzzy"),
        ("shard-1", "shard-12", "shard-1", "self"),
        ("x.test.t", "x.tsx", "x.test.t", "self"),
        # Error names ignore separators.
        ("valueerror", "value_error", "value_error", "fuzzy"),
        ("valueerror", "value error", "value error", "fuzzy"),
    ],
)
def test_choose_canonical_candidate_gates_identifiers(
    mention: str, candidate: str, canonical: str, strategy: str
) -> None:
    decision = choose_canonical_candidate(mention, [candidate])
    assert (decision.canonical_text, decision.strategy) == (
        canonical_entity_text(canonical),
        strategy,
    )


@pytest.mark.parametrize(
    ("a", "b", "mismatch"),
    [
        ("/tmp/semantic-repair", "/tmp/semantic-repair-v3", True),
        ("/tmp/pr26-merge", "/tmp/pr26-merge4", True),
        ("/tmp/run-20261118t2311", "/tmp/run-20261118t2311-v2", True),
        # A cut at a separator is still a cut of the longer name.
        ("/tmp/claude-", "/tmp/claude-1", False),
        ("/tmp/recheck-", "/tmp/recheck-20", False),
        ("/srv/data/cella", "/srv/data/cellar", False),
    ],
)
def test_a_numbered_sibling_is_not_a_cut_name(a: str, b: str, mismatch: bool) -> None:
    assert identifier_mismatch(a, b) is mismatch


def test_identity_merge_needs_the_same_kind_and_an_equal_key() -> None:
    # `src/components/x.tsx` keeps a refusal away, but only an equal key merges unasked.
    assert not identifier_mismatch("components/x.tsx", "src/components/x.tsx")
    decision = choose_canonical_candidate("b/docs/a.md", ["docs/a.md", "docs/b.md"])
    assert (decision.canonical_text, decision.strategy, decision.confidence) == (
        "docs/a.md",
        "fuzzy",
        1.0,
    )


@pytest.mark.asyncio
async def test_a_stored_refused_merge_heals_before_its_evidence_can_flip() -> None:
    # Main stored shard-13 -> shard-12; a third observation of shard-13 would have
    # flipped shard-12's whole cluster onto shard-13.
    ch = StubCH(
        [
            _row("shard-12", "shard-12", 1),
            _row("shard-13", "shard-12", 2),
            _row("shard 12", "shard-12"),
        ]
    )
    resolved = await resolve_entities_for_write(
        ch, org="o", namespace="n", entity_texts=["shard-13"]
    )
    assert resolved == {"shard-13": "shard-13"}
    assert [(r["mention_text"], r["canonical_text"], r["strategy"]) for r in ch.inserted] == [
        ("shard-13", "shard-13", "self")
    ]
    assert ch.inserted[0]["evidence_count"] == 3


@pytest.mark.asyncio
async def test_a_redirect_leaves_refused_cluster_members_on_their_own() -> None:
    # `server/x.py` was stored folded into the never-observed `a/server/x.py`; observing
    # `server/x.py` re-points that cluster, except a member the gate keeps apart.
    ch = StubCH(
        [
            _row("a/server/x.py", "a/server/x.py", 0),
            _row("b/server/x.py", "a/server/x.py"),
            _row("server/y.py", "a/server/x.py"),
        ]
    )
    resolved = await resolve_entities_for_write(
        ch, org="o", namespace="n", entity_texts=["/server/x.py"]
    )
    assert resolved == {"/server/x.py": "/server/x.py"}
    assert {r["mention_text"]: (r["canonical_text"], r["strategy"]) for r in ch.inserted} == {
        "/server/x.py": ("/server/x.py", "self"),
        "a/server/x.py": ("/server/x.py", "fuzzy"),
        "b/server/x.py": ("/server/x.py", "fuzzy"),
        "server/y.py": ("server/y.py", "self"),
    }


@pytest.mark.asyncio
async def test_a_redirect_does_not_carry_a_batch_decision_past_the_gate() -> None:
    # In one write `t/x.test.m` keeps its stored cut-name mapping to `t/x.test.mjs`
    # while `src/t/x.test.mjs` flips that cluster onto itself; `t/x.test.m` must not
    # follow, because the cut-name and longer-root tolerances do not compose.
    ch = StubCH(
        [
            _row("t/x.test.mjs", "t/x.test.mjs", 2),
            _row("t/x.test.m", "t/x.test.mjs", 1),
            _row("src/t/x.test.mjs", "t/x.test.mjs", 2),
        ]
    )
    resolved = await resolve_entities_for_write(
        ch, org="o", namespace="n", entity_texts=["t/x.test.m", "src/t/x.test.mjs"]
    )
    assert resolved == {"t/x.test.m": "t/x.test.m", "src/t/x.test.mjs": "src/t/x.test.mjs"}
    by_mention = {r["mention_text"]: (r["canonical_text"], r["strategy"]) for r in ch.inserted}
    assert by_mention == {
        "src/t/x.test.mjs": ("src/t/x.test.mjs", "self"),
        "t/x.test.m": ("t/x.test.m", "self"),
        "t/x.test.mjs": ("src/t/x.test.mjs", "fuzzy"),
    }
