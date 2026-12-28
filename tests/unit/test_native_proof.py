"""The words a native kind's release proves: a subset of what the kind declares, each
kind proven by a CI adapter, and nothing a missing proof would lift. The adapters'
recordings hold invented people only."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import MappingProxyType

import pytest

from server.knowledge.app import conformance, contract_view
from server.knowledge.domain import modes, native_proof
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.native_proof import (
    NATIVE_PROVEN,
    NativePersonListing,
    native_digest,
)
from server.knowledge.domain.source_contract import NATIVE_WORDS, DataSet
from server.knowledge.domain.sources import KnowledgeSource

_TESTS = Path(__file__).resolve().parents[1]
_ADAPTERS = _TESTS / "integration" / "native_conformance.py"
_RECORDINGS = _TESTS / "fixtures" / "native_conformance"
_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
# The names reserved for examples and tests, which no person's address can use.
_RESERVED = re.compile(
    r"(?:^|\.)(?:example\.(?:com|net|org)|example|test|invalid|localhost)$", re.I
)


def _adapter_kinds() -> set[str]:
    """The keys of `ADAPTERS`, read without importing the adapters' module."""
    for node in ast.parse(_ADAPTERS.read_text()).body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "ADAPTERS":
            assert isinstance(node.value, ast.Dict)
            return {ast.literal_eval(key) for key in node.value.keys if key is not None}
    raise AssertionError("ADAPTERS is not assigned in the adapters' module")


def test_a_kind_proves_only_words_it_declares() -> None:
    for kind, proven in NATIVE_PROVEN.items():
        assert proven <= NATIVE_WORDS[kind], kind


def test_every_proven_kind_has_its_ci_adapter() -> None:
    assert set(NATIVE_PROVEN) <= _adapter_kinds()


@pytest.mark.parametrize("kind", sorted(NATIVE_WORDS))
def test_an_unproven_removal_lifts_no_index(kind: str) -> None:
    src = KnowledgeSource(org="acme", namespace="team", name=kind, kind=kind, source_id="s-1")
    caps, _ = conformance.qualified(src, {})
    held = NATIVE_PROVEN.get(kind, frozenset())
    ceiling = modes.capability_ceiling(
        caps, DataSet("documents", NATIVE_WORDS[kind]), team_namespace=False, access=src.access
    )
    if not held & {"removal_evidence", "complete_enumeration"} or "list_changes" not in held:
        assert ceiling.name != "index"


def test_github_proves_every_word_it_declares_but_subscriptions() -> None:
    assert NATIVE_PROVEN["github"] == NATIVE_WORDS["github"] - {"subscriptions"}


def test_a_github_source_reads_at_index() -> None:
    """Its proven words lift its capability ceiling to `index` in a team namespace, and
    no term of the kind lowers the mode below it."""
    src = KnowledgeSource(
        org="acme", namespace="team", name="issues", kind="github", source_id="s-1"
    )
    caps, _ = conformance.qualified(src, {})
    data_set = DataSet("documents", NATIVE_WORDS["github"])
    ceiling = modes.capability_ceiling(caps, data_set, team_namespace=True, access="namespace")
    assert ceiling == modes.Rung("index")
    standing = contract_view.standing(src, {}, CardContract())
    assert {m.computed for _, _, m in standing.data_sets} == {modes.Rung("index")}


def test_the_native_digest_moves_with_the_release_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    before = native_digest("linear")
    assert before == native_digest("linear") and before != native_digest("notion")
    proven = {**NATIVE_PROVEN, "linear": NATIVE_PROVEN["linear"] | {"list_changes"}}
    monkeypatch.setattr(native_proof, "NATIVE_PROVEN", MappingProxyType(proven))
    assert native_digest("linear") != before


def test_the_native_digest_moves_with_the_person_listing_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a release that changes a kind's verdict keeps its spec digest, or when
    one kind's verdict moves another kind's digest."""
    monkeypatch.setattr(native_proof, "NATIVE_PERSON_LISTING", MappingProxyType({}))
    before, linear = native_digest("notion"), native_digest("linear")
    digests = set()
    for verdict in (
        NativePersonListing(proven=True, reason="", enumeration_complete=False),
        NativePersonListing(proven=True, reason="", enumeration_complete=True),
        NativePersonListing(
            proven=False, reason="failed:revocation:revoked_listed", enumeration_complete=None
        ),
    ):
        monkeypatch.setattr(
            native_proof, "NATIVE_PERSON_LISTING", MappingProxyType({"notion": verdict})
        )
        digests.add(native_digest("notion"))
        assert native_digest("linear") == linear
    assert len(digests) == 3 and before not in digests


def test_the_recordings_address_reserved_domains_only() -> None:
    files = sorted(_RECORDINGS.rglob("*.json"))
    assert files
    for path in files:
        for domain in _ADDRESS.findall(path.read_text()):
            assert _RESERVED.search(domain), (path.relative_to(_TESTS), domain)
