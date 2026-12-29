"""Capacity classes: the bounds each class admits, the state of a deployment against the
class declared for it, the SLO marks, and the texts that name the next class run."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import get_args

import pytest
import yaml
from pydantic import ValidationError

from server.core import capacity_class as cc
from server.core.backup_groups import CapacityClass
from server.core.vectors.index.classes import (
    SIZED_TABLES,
    UNSIZED,
    VECTOR_COLUMNS,
    Excluded,
    sized_tables,
)
from server.settings import Settings, settings

ROOT = Path(__file__).resolve().parents[2]
NEXT_100M = (
    "the 100m class runs, one per memory authority, on the reference shape "
    "(docs/benchmarks/running.md), then set capacity_class to 100m"
)


def _at(share: float, kind: str = "vectors", cls: str = "10m") -> cc.Observed:
    """A deployment at `share` of the `kind` bound of `cls`, and empty on the others."""
    bound = getattr(cc.BOUNDS[cls], kind)  # type: ignore[index]
    sizes = {"vectors": 0, "documents": 0, "namespaces": 0, kind: round(share * bound)}
    return cc.Observed(**sizes)


def test_the_bounds_pin_each_class_and_only_the_two_smallest_are_built() -> None:
    assert {
        n: (b.vectors, b.documents, b.largest_collection, b.namespaces, b.built)
        for n, b in cc.BOUNDS.items()
    } == {
        "10m": (10_000_000, 1_000_000, 3_000_000, 10_000, True),
        "100m": (100_000_000, 10_000_000, 30_000_000, 10_000, True),
        "1b": (1_000_000_000, 100_000_000, None, None, False),
        "10b": (10_000_000_000, 1_000_000_000, None, None, False),
        "100b": (100_000_000_000, 10_000_000_000, None, None, False),
    }
    assert cc.ORDER == get_args(cc.ClassName)
    assert get_args(CapacityClass) == tuple(n for n, b in cc.BOUNDS.items() if b.built)


def test_the_setting_takes_the_built_classes_alone() -> None:
    field = Settings.model_fields["capacity_class"]
    assert Settings().capacity_class == ""
    assert set(get_args(field.annotation)) == {"", *get_args(CapacityClass)}
    with pytest.raises(ValidationError):
        Settings(capacity_class="1b")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("share", "state"),
    [
        (0.0, "within"),
        (0.5, "within"),
        (0.8, "within"),
        (0.85, "near_bound"),
        (1.0, "near_bound"),
        (1.01, "above_class"),
    ],
)
def test_the_state_follows_the_share(share: float, state: str) -> None:
    j = cc.judge("10m", _at(share))
    assert (j.state, j.bound_used, j.bound) == (state, "vectors", 10_000_000)
    assert j.share == pytest.approx(share)


def test_the_bound_used_is_the_largest_share_and_a_tie_goes_in_order() -> None:
    documents = cc.judge("10m", cc.Observed(1_000_000, 900_000, 10))
    assert (documents.bound_used, documents.share) == ("documents", 0.9)
    tie = cc.judge("10m", cc.Observed(5_000_000, 500_000, 5_000))
    assert tie.bound_used == "vectors"
    later = cc.judge("10m", cc.Observed(0, 500_000, 5_000))
    assert later.bound_used == "documents"


def test_10m_near_its_bound_admits_its_own_slos_and_none_of_100m() -> None:
    j = cc.judge("10m", _at(0.85))
    marks = cc.marks(j)
    assert len(marks) == 2 * len(cc.SLOS)
    assert {m["mark"] for m in marks if m["class"] == "10m"} == {"admitted"}
    assert {m["mark"] for m in marks if m["class"] == "100m"} == {"not_admitted"}
    assert {m["key"] for m in marks} == {s.key for s in cc.SLOS}


@pytest.mark.parametrize("admitted", ["", "10m"])
def test_above_the_class_or_with_none_admitted_every_slo_reads_not_admitted(
    admitted: str,
) -> None:
    j = cc.judge(admitted, _at(1.01))
    assert {m["mark"] for m in cc.marks(j)} == {"not_admitted"}


def test_none_admitted_names_the_first_class_run() -> None:
    j = cc.judge("", _at(0.5))
    assert (j.admitted, j.state, j.share, j.next_class, j.next_built) == (
        None,
        "none_admitted",
        None,
        "10m",
        True,
    )
    assert cc.next_run(j) == NEXT_100M.replace("100m", "10m")
    assert cc.detail(j).startswith("no capacity class admitted: published SLOs read not_admitted")
    assert cc.incident_text(j) == "" and not cc.warns(j)


def test_none_admitted_names_the_first_class_the_deployment_fits() -> None:
    # Above 10m's vectors bound: 10m's class run would admit a class it is already above.
    above_10m = cc.judge("", cc.Observed(80_000_000, 0, 0))
    assert (above_10m.next_class, above_10m.next_built) == ("100m", True)
    assert cc.next_run(above_10m) == NEXT_100M
    # Above 100m's documents bound.
    j = cc.judge("", cc.Observed(0, 20_000_000, 0))
    assert (j.next_class, j.next_built) == ("1b", False)
    assert cc.next_run(j) == "the 1b class run, which is not built yet"
    # Above every class's vectors bound, and above the namespaces bound of 10m, which no
    # larger class raises, as when a class is declared: the bound that rules out every
    # class is named.
    for seen, kind in (
        (cc.Observed(200_000_000_000, 0, 0), "vectors"),
        (cc.Observed(0, 0, 15_000), "namespaces"),
    ):
        beyond = cc.judge("", seen)
        assert (beyond.next_class, beyond.next_built, beyond.blocks) == (None, False, (kind,))
        assert cc.next_run(beyond) == f"a class that admits more {kind}, and none is defined"
    declared = cc.judge("10m", cc.Observed(0, 0, 12_000))
    assert (declared.state, declared.next_class) == ("above_class", None)
    assert cc.next_run(declared) == "a class that admits more namespaces, and none is defined"


def test_with_no_next_class_the_bound_that_rules_out_every_later_class_is_named() -> None:
    # Vectors are the bound used, and 100m admits more of them; the namespaces bound,
    # which every class holds at 10,000, is what rules out each later class.
    j = cc.judge("10m", cc.Observed(15_000_000, 0, 12_000))
    assert (j.state, j.bound_used, j.next_class, j.blocks) == (
        "above_class",
        "vectors",
        None,
        ("namespaces",),
    )
    assert cc.next_run(j) == "a class that admits more namespaces, and none is defined"
    assert cc.incident_text(j) == (
        "capacity class 10m: past its vectors bound; published SLOs read not_admitted; the "
        "next class needs a class that admits more namespaces, and none is defined"
    )
    # Past both bounds at every class: each is named.
    both = cc.judge("10m", cc.Observed(200_000_000_000, 0, 12_000))
    assert both.blocks == ("vectors", "namespaces")
    assert cc.next_run(both) == (
        "a class that admits more vectors and namespaces, and none is defined"
    )
    # A next class leaves nothing to rule out.
    assert cc.judge("10m", cc.Observed(15_000_000, 0, 8_500)).blocks == ()


def test_a_bound_a_class_leaves_undefined_is_the_last_an_earlier_class_defines() -> None:
    assert {c: dict(b) for c, b in cc.IN_FORCE.items()} == {
        c: {
            "vectors": cc.BOUNDS[c].vectors,
            "documents": cc.BOUNDS[c].documents,
            "namespaces": 10_000,
        }
        for c in cc.ORDER
    }


def test_100m_names_the_unbuilt_next_class() -> None:
    j = cc.judge("100m", _at(0.9, cls="100m"))
    assert (j.next_class, j.next_built) == ("1b", False)
    assert cc.incident_text(j) == (
        "capacity class 100m: past 80% of its vectors bound; the next class needs the 1b "
        "class run, which is not built yet"
    )


def test_the_next_class_is_the_first_the_deployment_fits_that_raises_the_bound_used() -> None:
    # No class raises 10m's namespaces bound: 100m keeps it, and larger classes leave it.
    namespaces = cc.judge("10m", cc.Observed(500_000, 10_000, 9_000))
    assert (namespaces.bound_used, namespaces.next_class, namespaces.next_built) == (
        "namespaces",
        None,
        False,
    )
    assert cc.incident_text(namespaces) == (
        "capacity class 10m: past 80% of its namespaces bound; the next class needs a class "
        "that admits more namespaces, and none is defined"
    )
    # Past its vectors bound and near its namespaces one, the deployment is admitted under
    # 100m, which raises the vectors bound and keeps the namespaces one.
    above = cc.judge("10m", cc.Observed(12_000_000, 0, 8_500))
    assert (above.state, above.bound_used, above.next_class, above.keeps) == (
        "above_class",
        "vectors",
        "100m",
        ("namespaces",),
    )
    assert cc.judge("100m", above.observed).state == "near_bound"
    assert cc.incident_text(above) == (
        "capacity class 10m: past its vectors bound; published SLOs read not_admitted; the "
        f"next class needs {NEXT_100M}; 100m does not raise the namespaces bound"
    )
    near = cc.judge("10m", cc.Observed(9_000_000, 0, 8_500))
    assert (near.next_class, near.keeps) == ("100m", ("namespaces",))
    # A larger class the deployment is above is passed over.
    far = cc.judge("10m", cc.Observed(150_000_000, 0, 0))
    assert (far.next_class, far.next_built, far.keeps) == ("1b", False, ())
    assert cc.next_run(far) == "the 1b class run, which is not built yet"
    # A documents bound is one 100m raises.
    documents = cc.judge("10m", cc.Observed(0, 900_000, 8_000))
    assert (documents.next_class, documents.keeps) == ("100m", ())
    assert cc.next_run(documents) == NEXT_100M
    # Within its class, the next class is the next larger one, whatever bound is used.
    small = cc.judge("10m", _at(0.5, "namespaces"))
    assert (small.bound_used, small.next_class, cc.next_run(small)) == (
        "namespaces",
        "100m",
        NEXT_100M,
    )
    largest = cc.judge("100b", _at(0.5, cls="100b"))
    assert (largest.next_class, cc.next_run(largest)) == (
        None,
        "a larger class, and none is defined",
    )


def test_the_detail_names_the_bound_used_and_the_other_bounds() -> None:
    j = cc.judge("10m", cc.Observed(8_500_000, 400_000, 2_300))
    assert cc.detail(j) == (
        "10m admitted; bound used: vectors 10,000,000; observed 8,500,000 (85%); "
        "documents 400,000 of 1,000,000; namespaces 2,300 of 10,000"
    )
    assert cc.warns(j)


def test_the_incident_names_the_class_and_the_next_run_and_carries_no_count() -> None:
    near = cc.judge("10m", cc.Observed(8_500_000, 400_000, 2_300))
    above = cc.judge("10m", cc.Observed(12_345_678, 400_000, 2_300))
    assert cc.incident_text(near) == (
        f"capacity class 10m: past 80% of its vectors bound; the next class needs {NEXT_100M}"
    )
    assert cc.incident_text(above) == (
        "capacity class 10m: past its vectors bound; published SLOs read not_admitted; the "
        f"next class needs {NEXT_100M}"
    )
    # The unauthenticated readiness probe shows the text: no count reaches it.
    for j in (near, above, cc.judge("100m", _at(2.0, cls="100m"))):
        assert not re.search(r"\d{4,}", cc.incident_text(j))
        # The doctor line appends the same warning to the counts.
        assert cc.incident_text(j) == f"capacity class {j.admitted}: {cc.warning(j)}"
    assert cc.warning(cc.judge("10m", _at(0.5))) == ""


def test_the_summary_is_the_health_checks_data_block() -> None:
    j = cc.judge("10m", cc.Observed(8_500_000, 400_000, 2_300))
    block = cc.summary(j)
    assert {k: block[k] for k in ("class", "state", "share", "bound_used", "bound")} == {
        "class": "10m",
        "state": "near_bound",
        "share": 0.85,
        "bound_used": "vectors",
        "bound": 10_000_000,
    }
    assert (block["vectors"], block["documents"], block["namespaces"]) == (
        8_500_000,
        400_000,
        2_300,
    )
    assert block["next_run"] == NEXT_100M and block["slos"] == cc.marks(j)
    # Each class reports its bounds in force: 1b holds the namespaces bound 10m defines.
    assert block["classes"][2] == {  # type: ignore[index]
        "class": "1b",
        "built": False,
        "bounds": {
            "vectors": 1_000_000_000,
            "documents": 100_000_000,
            "namespaces": 10_000,
            "largest_collection": None,
        },
    }


def test_every_table_of_a_class_states_whether_it_counts_toward_the_size() -> None:
    tables = {t for (t, _), c in VECTOR_COLUMNS.items() if not isinstance(c, Excluded)}
    assert set(SIZED_TABLES) | set(UNSIZED) == tables
    assert not set(SIZED_TABLES) & set(UNSIZED)
    assert len(SIZED_TABLES) == len(set(SIZED_TABLES))


def test_the_reading_counts_each_corpus_vector_once() -> None:
    # The coded copies, a cut of code_chunks and a rollup of queries are no corpus, and
    # the event stream's column is no class's.
    copied = {"chunk_ivf", "memory_ivf", "memory_chunk_ivf"}
    assert copied | {"code_chunks_prefix", "query_nodes"} <= UNSIZED.keys()
    assert isinstance(VECTOR_COLUMNS[("events", "embedding")], Excluded)
    # A graph or staging table holds a copy of a base table's vectors.
    copies = {"chunk_vectors", "chunk_vectors_2", "memory_vectors", "code_hnsw"}
    assert not (copies | UNSIZED.keys()) & set(SIZED_TABLES)
    assert {"chunks", "memory_embeddings", "code_chunks"} <= set(SIZED_TABLES)
    # The namespaces counted are the active ones, each once.
    assert "FROM loom.namespaces FINAL WHERE active" in cc.READING_SQL
    assert cc.parse_reading({"class_vectors": 3, "class_documents": None}) == cc.Observed(3, 0, 0)


def test_a_code_labels_own_table_counts_and_its_prefix_twin_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sized_tables() == SIZED_TABLES
    routes = {
        "small-model": {"table": "loom.code_small", "dim": 256},
        # A twin of the served label's rows, a table outside Loom's database, and the
        # default table, which is counted already.
        "prefix:256:served-model": {"table": "loom.code_twin", "dim": 256},
        "elsewhere": {"table": "archive.code_far", "dim": 256},
        "served-model": "loom.code_chunks",
    }
    monkeypatch.setattr(settings, "code_vector_tables", json.dumps(routes))
    assert sized_tables() == (*SIZED_TABLES, "code_small")
    # Under a configured database, a table named by it or by the alias is Loom's.
    monkeypatch.setattr(settings, "ch_database", "loom_blue")
    routes["mid-model"] = {"table": "loom_blue.code_mid", "dim": 512}
    monkeypatch.setattr(settings, "code_vector_tables", json.dumps(routes))
    assert sized_tables() == (*SIZED_TABLES, "code_small", "code_mid")


def test_the_class_alert_fires_at_the_near_share() -> None:
    rules = yaml.safe_load((ROOT / "deploy/helm/loom/rules/vector-index.rules.yaml").read_text())
    (clause,) = (
        r
        for g in rules["groups"]
        for r in g["rules"]
        if r.get("alert") == "LoomCapacityClassNearBound"
    )
    assert "loom_capacity_class_share_ratio" in clause["expr"]
    threshold = float(re.search(r">\s*([0-9.]+)\s*$", clause["expr"].strip()).group(1))  # type: ignore[union-attr]
    assert threshold == cc.NEAR_SHARE
