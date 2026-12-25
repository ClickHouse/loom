"""The public decision stratum's free tier: its schema, its coverage per origin and its
references, checked on every change with no server."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from bench import decision_strata as b
from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain import decision_strata as ds
from tests.unit.test_public_copy import PATTERNS, _names_violation

DATASET = b.ROOT / "bench" / "datasets" / "decision_strata"
DATA = b.load_dataset(DATASET)
ITEMS = DATA.strata_items()
MINIMUM = 100
# Markup a Markdown reader would turn into something else, so a document's text would no
# longer be the text the server reads from the uploaded file.
MARKUP = re.compile(r"^[#>*+-]|^\d+\.|[`*_\[\]<>|]", re.MULTILINE)


def _roster() -> set[str]:
    """The names in the first column of the README's People table."""
    readme = (DATASET / "README.md").read_text(encoding="utf-8")
    people = readme.split("\n## People\n", 1)[1].split("\n## ", 1)[0]
    rows = [line.split("|")[1].strip() for line in people.splitlines() if line.startswith("|")]
    return set(rows[2:])  # past the header and its rule


def _rows(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (DATASET / name).read_text().splitlines()]


def _stating(pointer: ds.Pointer) -> list[ds.GoldDecision]:
    """The gold decisions of the pointer's item whose support overlaps its span."""
    return [
        g
        for g in DATA.gold
        if g.item == pointer.item and any(pointer.span.overlaps(s) for s in g.support)
    ]


def _check(dataset: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    code = b.main(["check", "--dataset", str(dataset), "--minimum", str(MINIMUM)])
    return code, capsys.readouterr().out.splitlines()


def _edited(tmp_path: Path, edit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> Path:
    dataset = tmp_path / "dataset"
    shutil.copytree(DATASET, dataset)
    rows = edit(_rows("gold.jsonl"))
    (dataset / "gold.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return dataset


def test_the_harness_reads_the_public_stratum_by_default() -> None:
    assert b.DATASET == DATASET


def test_check_with_a_minimum_of_100_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert _check(DATASET, capsys) == (0, [])


def test_every_item_is_synthetic_and_every_person_is_on_the_roster() -> None:
    roster = _roster()
    assert {it.licence for it in DATA.items.values()} == {"synthetic"}
    assert {t.speaker for it in DATA.items.values() for t in it.turns} <= roster
    person = b.person_of(DATA)
    named = {
        person(g.item, span) for g in DATA.gold for span in (g.maker, g.owner) if span is not None
    }
    assert named <= roster


def test_the_files_pass_the_public_copy_checker() -> None:
    violations = [
        f"{path.name}:{n}"
        for path in sorted(DATASET.iterdir())
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _names_violation(f"bench/datasets/decision_strata/{path.name}", line)
        or any(p.search(line) for p in PATTERNS.values())
    ]
    assert violations == []


def test_items_keep_the_shapes_the_run_loads() -> None:
    for it in DATA.items.values():
        if it.origin == "document":
            assert not MARKUP.search(it.text), it.id
        elif it.origin == "meeting":
            assert 20 <= len(it.turns) <= 60, it.id


def test_every_origin_holds_the_owners_and_pairs_its_recall_figures_need() -> None:
    owners = {o: 0 for o in STRATUM_ORIGINS}
    for g in DATA.gold:
        owners[ITEMS[g.item].origin] += g.owner is not None
    pairs = ds.pairs_by_origin(ITEMS, DATA.gold)
    for o in STRATUM_ORIGINS:
        assert owners[o] >= ds.RECALL_MINIMUM, o
        assert pairs.get(o, 0) >= ds.RECALL_MINIMUM, o


def test_at_least_ten_same_decision_groups_span_three_origins() -> None:
    group = {g.ref: g.ref for g in DATA.gold}

    def root(ref: str) -> str:
        while group[ref] != ref:
            ref = group[ref]
        return ref

    for g in DATA.gold:
        for p in g.same_as:
            group[root(g.ref)] = root(_stating(p)[0].ref)
    origins: dict[str, set[str]] = {}
    for g in DATA.gold:
        origins.setdefault(root(g.ref), set()).add(ITEMS[g.item].origin)
    assert sum(len(o) >= 3 for o in origins.values()) >= 10


def test_every_due_parses_every_ref_is_unique_and_every_pointer_resolves() -> None:
    rows = _rows("gold.jsonl")
    assert all(date.fromisoformat(r["due"]).isoformat() == r["due"] for r in rows if "due" in r)
    refs = [g.ref for g in DATA.gold]
    assert len(refs) == len(set(refs))
    for g in DATA.gold:
        for p in g.same_as:
            assert p.item != g.item and ITEMS[p.item].set_id == ITEMS[g.item].set_id != ""
            assert len(_stating(p)) == 1, (g.ref, p.item)


@pytest.mark.parametrize("origin", STRATUM_ORIGINS)
def test_an_origin_without_gold_fails_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], origin: str
) -> None:
    dataset = _edited(tmp_path, lambda rows: [r for r in rows if ITEMS[r["item"]].origin != origin])
    code, lines = _check(dataset, capsys)
    assert code == 1
    assert f"origin {origin}: 0 gold decisions, fewer than {MINIMUM}" in lines


def test_email_items_without_same_as_pointers_fail_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def unlink(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            if ITEMS[r["item"]].origin == "email":
                r.pop("same_as", None)
        return rows

    code, lines = _check(_edited(tmp_path, unlink), capsys)
    assert code == 1
    assert "origin email: 0 same-decision item pairs, fewer than 30" in lines


def test_a_pointer_to_a_missing_item_fails_with_its_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    linked = next(g for g in DATA.gold if g.same_as)

    def dangle(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        row = next(r for r in rows if r["ref"] == linked.ref)
        row["same_as"][0]["item"] = "meeting-99"
        return rows

    set_id = ITEMS[linked.item].set_id
    assert _check(_edited(tmp_path, dangle), capsys) == (
        1,
        [
            f"gold {linked.ref}: same_as names item meeting-99, which is not another item of set {set_id}"
        ],
    )
