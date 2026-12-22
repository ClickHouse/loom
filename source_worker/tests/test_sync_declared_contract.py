"""The contract a spec declares on a turn's last commit: sent on every done commit to a
server that lists `contract_declared`, never to one that does not, and never for a spec
that declares none. The widest contract the spec takes is one the server's commit takes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from conformance_fakes import PAIRS, block
from loom_source_worker import sync
from loom_source_worker.conformance import spec
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, run_turn
from turn_fakes import Loom, Pages

_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.commit"]["input"])
_DECLARES = ["budget_reservations", "contract_v2", "contract_declared"]
CONTRACT: dict[str, Any] = {
    "data_sets": [{"name": "pages", "words": ["listing", "removal_evidence"]}],
    "lag_bounds": {"content_s": 600},
    "terms": {"storage": "bounded", "bounded_days": 30, "note": "Copies kept thirty days."},
    "credential_mode": "service",
}
# Every field at its bound: as many data sets and words as the spec takes, the widest
# bounds, the longest note.
WIDEST: dict[str, Any] = {
    "data_sets": [
        {"name": f"set-{n:02d}" + "x" * 58, "words": list(spec.WORDS)}
        for n in range(spec.DATA_SETS_MAX)
    ],
    "lag_bounds": dict.fromkeys(
        ("content_s", "permissions_s", "discoverability_s", "deletion_s"), spec.LAG_BOUND_MAX_S
    ),
    "terms": {
        "storage": "bounded",
        "bounded_days": spec.ROLLING_DAYS_MAX,
        "note": "n" * spec.TERMS_NOTE_MAX,
    },
    "credential_mode": "none",
}


@pytest.fixture(autouse=True)
def _no_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})


def _backend(tmp_path: Path, contract: dict[str, Any] | None) -> tuple[ServiceBackend, str]:
    """A pages profile whose `conformance` block declares `contract`, or none."""
    token = tmp_path / "upstream-token"
    token.write_text("a-token")
    conformance = block(PAIRS / "service_auth" / "meets")
    if contract is not None:
        conformance["contract"] = contract
    document: dict[str, Any] = {
        "reader": "pages",
        "documents": {"a": "text a", "b": "text b"},
        "origin": "https://wiki.example.com",
        "credential_file": str(token),
        "conformance": conformance,
    }
    profile = parse_profile(json.dumps(document).encode())
    return ServiceBackend([profile], readers={"pages": Pages}), profile.digest


def _turn(tmp_path: Path, contract: dict[str, Any] | None, features: list[str] | None) -> Loom:
    backend, digest = _backend(tmp_path, contract)
    loom = Loom(digest=digest)
    loom.features = features

    async def run() -> None:
        try:
            report = await run_turn(
                loom,
                backend,
                readers=[loom.reader],
                digests=[digest],
                limits=SyncLimits(),
                now=asyncio.get_running_loop().time,
                sleep=asyncio.sleep,
            )
        finally:
            await backend.aclose()
        assert report.outcome == "done"

    asyncio.run(run())
    return loom


def test_the_last_commit_carries_the_declared_contract(tmp_path: Path) -> None:
    loom = _turn(tmp_path, CONTRACT, _DECLARES)
    *earlier, last = loom.sent("commit")
    assert earlier and not any("contract" in commit for commit in earlier)
    assert last["done"] is True
    assert last["contract"] == CONTRACT
    _COMMIT.validate({**last, "org": "acme"})


@pytest.mark.parametrize(
    "features",
    [None, ["budget_reservations", "contract_v2"]],
    ids=["no features", "an older server"],
)
def test_a_server_that_does_not_store_it_is_sent_none(
    tmp_path: Path, features: list[str] | None
) -> None:
    loom = _turn(tmp_path, CONTRACT, features)
    assert not any("contract" in commit for commit in loom.sent("commit"))


def test_a_spec_that_declares_none_sends_none(tmp_path: Path) -> None:
    loom = _turn(tmp_path, None, _DECLARES)
    assert not any("contract" in commit for commit in loom.sent("commit"))


# Fails when the spec takes a contract the server's commit refuses: a refused commit would
# fail every turn of the source.
def test_the_widest_contract_the_spec_takes_is_one_the_commit_takes() -> None:
    declared = spec.Contract.model_validate_json(json.dumps(WIDEST))
    _COMMIT.validate(
        {"org": "acme", "namespace": "team", "name": "wiki", "claim": "c", "seq": 1}
        | {"contract": declared.wire()}
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"data_sets": [{"name": "pages"}, {"name": "pages"}]},
        {"data_sets": [{"name": "pages", "words": ["teleport"]}]},
        {"lag_bounds": {"content_s": 1}},
        {"terms": {"storage": "allowed", "bounded_days": 3}},
        {"rate": 1},
    ],
)
def test_a_contract_of_another_shape_is_refused_by_the_spec(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        spec.Contract.model_validate_json(json.dumps(bad))
