"""The contract a worker's spec declares: stored from a done commit for the assigned
digest, read back only for that digest, and the source's contract built from it, a native
kind's from its release; and the worker's spec model held to the server's commit model."""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.knowledge.api import models_contract
from server.knowledge.api.models_contract import DeclaredContract
from server.knowledge.app import conformance
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET
from server.knowledge.domain.native_proof import NATIVE_PROVEN
from server.knowledge.domain.source_contract import (
    NATIVE_WORDS,
    WORDS,
    Contract,
    LagBounds,
    Terms,
)
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_source_conformance import DIGEST, OTHER, _assigned, _report, _stored

ROOT = Path(__file__).resolve().parents[2]
BOUNDS = LagBounds(content_s=990, permissions_s=3600, discoverability_s=3600, deletion_s=86400)
DECLARED: dict[str, Any] = {
    "data_sets": [
        {"name": "pages", "words": ["listing", "removal_evidence", "a_later_word"]},
        {"name": "files"},
    ],
    "lag_bounds": {"content_s": 600, "deletion_s": 172_800},
    "terms": {"storage": "bounded", "bounded_days": 30, "note": "Copies kept thirty days."},
    "credential_mode": "obo",
}
LIVE = {"listing": ("proven", ""), "removal_evidence": ("proven", ""), "search": ("proven", "")}


def _contract(src: KnowledgeSource, detail: dict[str, Any]) -> Contract:
    """The source's contract over BOUNDS, its words read from `detail`."""
    caps, _ = conformance.qualified(src, detail)
    return conformance.contract_for(src, detail, caps, bounds=BOUNDS)


def _detail(contract: dict[str, Any] | None = DECLARED, *, digest: str = DIGEST) -> dict[str, Any]:
    """A worker source's sync state: a live report of `DIGEST` and the contract a done
    commit declared for `digest`."""
    declared = None if contract is None else DeclaredContract.model_validate(contract)
    return conformance.contract_recorded(
        _stored(_report(**LIVE)), declared, profile_digest=digest, done=True
    )


def test_only_a_done_commit_stores_the_contract_for_the_assigned_digest() -> None:
    declared = DeclaredContract.model_validate(DECLARED)
    before = {"status": "ok"}
    after = conformance.contract_recorded(before, declared, profile_digest=DIGEST, done=True)
    assert after[conformance.CONTRACT_KEY]["digest"] == DIGEST
    assert DeclaredContract.model_validate(after[conformance.CONTRACT_KEY]["contract"]) == declared
    assert before == {"status": "ok"}  # the detail read is left as it was
    assert (
        conformance.contract_recorded(before, declared, profile_digest=DIGEST, done=False) is before
    )
    assert conformance.contract_recorded(before, None, profile_digest=DIGEST, done=True) is before


def _stored_as(contract: object) -> dict[str, Any]:
    """`_detail()` with `contract` as the value stored for `DIGEST`, as another build may
    have written it."""
    return {**_detail(), conformance.CONTRACT_KEY: {"digest": DIGEST, "contract": contract}}


def test_a_stored_contract_is_read_for_its_digest_alone() -> None:
    detail = _detail()
    assert conformance.declared_of(detail, DIGEST) == DeclaredContract.model_validate(DECLARED)
    assert conformance.declared_of(detail, OTHER) is None
    assert conformance.declared_of(detail, "") is None


# Fails when a contract a later build stored with a key this build does not know reads as
# none, which after a rollback drops its data sets and allows copies its terms bound.
def test_a_key_this_build_does_not_know_is_ignored() -> None:
    later = DECLARED | {
        "data_sets": [d | {"a_later_key": 1} for d in DECLARED["data_sets"]],
        "terms": DECLARED["terms"] | {"a_later_key": True},
        "a_later_part": {},
    }
    assert _contract(_assigned(), _stored_as(later)) == _contract(_assigned(), _detail())


# Fails when a contract stored for the assigned digest that this build cannot read reads
# as none, whose terms allow copies: unreadable state never raises a rung.
@pytest.mark.parametrize(
    "raw",
    [{"data_sets": 3}, {"terms": {"storage": "shared"}}, "not an object", None],
    ids=["a part of another type", "a value this build does not know", "no object", "null"],
)
def test_a_contract_this_build_cannot_read_forbids_copies(raw: object) -> None:
    contract = _contract(_assigned(), _stored_as(raw))
    (only,) = contract.data_sets
    assert only.name == DEFAULT_DATA_SET
    assert (contract.lag_bounds, contract.terms) == (BOUNDS, Terms("forbidden"))


# Fails when a worker source's contract is not its spec's, a declared bound loosens the
# deployment's, or a word this build does not know is read as one.
def test_a_worker_sources_contract_is_the_one_its_spec_declared() -> None:
    contract = _contract(_assigned(), _detail())
    assert contract.engine == "worker"
    pages, files = contract.data_sets
    assert (pages.name, pages.declared) == ("pages", frozenset({"listing", "removal_evidence"}))
    # A data set that names no word holds every word the report claims.
    claimed = frozenset(w for w, s in contract.capabilities.words.items() if s.declared)
    assert (files.name, files.declared) == ("files", claimed)
    assert contract.lag_bounds == LagBounds(600, 3600, 3600, 86400)
    assert contract.terms == Terms("bounded", 30, "Copies kept thirty days.")
    assert contract.credential_mode == "obo"
    # The words are proven by the report alone, whatever the contract declares.
    assert contract.capabilities == conformance.qualified(_assigned(), _detail())[0]


@pytest.mark.parametrize(
    "detail",
    [_detail(digest=OTHER), _detail(None), _stored(_report(**LIVE))],
    ids=["another digest", "no contract", "an older server's state"],
)
def test_without_a_contract_of_its_digest_a_worker_source_has_one_data_set(
    detail: dict[str, Any],
) -> None:
    contract = _contract(_assigned(), detail)
    (only,) = contract.data_sets
    assert only.name == DEFAULT_DATA_SET
    assert (contract.lag_bounds, contract.terms) == (BOUNDS, Terms("allowed"))
    assert contract.credential_mode == "service"


def test_a_native_kinds_contract_is_its_releases() -> None:
    src = KnowledgeSource(org="acme", namespace="team", name="wiki", kind="notion", source_id="s-1")
    contract = _contract(src, {})
    (only,) = contract.data_sets
    assert (contract.engine, only.name) == ("native", DEFAULT_DATA_SET)
    assert only.declared == NATIVE_WORDS["notion"]
    proven = {w for w, s in contract.capabilities.words.items() if s.proven}
    assert proven == NATIVE_PROVEN["notion"]
    assert contract.lag_bounds == BOUNDS
    connected = dataclasses.replace(src, credential_mode="connected")
    assert _contract(connected, {}).credential_mode == "connected"


@pytest.mark.parametrize(
    "bad",
    [
        {"data_sets": [{"name": "Pages"}]},
        {"data_sets": [{"name": "pages"}, {"name": "pages"}]},
        {"lag_bounds": {"content_s": 1}},
        {"terms": {"storage": "bounded"}},
        {"credential_mode": "borrowed"},
        {"rate": 1},
    ],
)
def test_a_contract_of_another_shape_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        DeclaredContract.model_validate(bad)


def _constants(path: str) -> dict[str, Any]:
    """The module's top-level constants, read from its source without importing it."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return {
        node.target.id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.value is not None
        and isinstance(node.value, ast.Constant)
    }


# Fails when the worker's spec takes a contract the server's commit model refuses. The
# worker package is not installed beside the server's unit tests: its bounds are read from
# its source, and its tests validate its widest contract against the commit's schema.
def test_the_worker_spec_takes_no_contract_the_server_refuses() -> None:
    worker = _constants("source_worker/loom_source_worker/conformance/spec.py")
    assert worker["LAG_BOUND_MIN_S"] >= models_contract.LAG_BOUND_MIN_S
    assert worker["LAG_BOUND_MAX_S"] <= models_contract.LAG_BOUND_MAX_S
    assert worker["ROLLING_DAYS_MAX"] <= models_contract.ROLLING_DAYS_MAX
    assert worker["DATA_SETS_MAX"] <= models_contract.MODES_MAX
    # A data set of the worker's spec names at most as many words as it knows, the server's.
    assert len(WORDS) <= models_contract.DECLARED_WORDS_MAX
    assert worker["TERMS_NOTE_MAX"] <= models_contract.TERMS_NOTE_MAX
