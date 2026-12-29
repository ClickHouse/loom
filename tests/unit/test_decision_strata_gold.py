"""The public decision stratum's free tier: its schema, its coverage per origin and its
references, checked on every change with no server."""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bench import decision_strata as b
from scripts.gates.public_copy import public
from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain import decision_strata as ds

DATASET = b.ROOT / "bench" / "datasets" / "decision_strata"
DATA = b.load_dataset(DATASET)
ITEMS = DATA.strata_items()
BY_ITEM = ds._by_item(ITEMS, DATA.gold)
MINIMUM = b.VERIFIED_MINIMUM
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


def _stated_by_quote(item: b.DatasetItem, span: ds.Span) -> list[str]:
    """The refs of the gold decisions a quote of `span` states once a run places it back in
    the item (`place_quote`)."""
    text = item.turns[span.turn - 1].text if span.turn else item.text
    placed = b.place_quote(item, text if span.whole_turn else text[span.start : span.end])
    return [] if placed is None else [g.ref for g in ds._stating(BY_ITEM, item.id, placed)]


def _check(dataset: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    code = b.main(["check", "--dataset", str(dataset), "--minimum", str(MINIMUM)])
    return code, capsys.readouterr().out.splitlines()


def _edited(tmp_path: Path, edit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> Path:
    dataset = tmp_path / "dataset"
    shutil.copytree(DATASET, dataset)
    rows = edit(_rows("gold.jsonl"))
    (dataset / "gold.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return dataset


def test_check_with_a_minimum_of_100_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    """Every origin holds 100 gold decisions, 30 naming an owner and 30 same-decision item
    pairs; every due is a date, every ref is unique, and every `same_as` pointer names
    exactly one gold decision of another item of its set."""
    # No --dataset: the make target's own command, on the stratum the harness reads by default.
    assert b.main(["check", "--minimum", str(MINIMUM)]) == 0
    assert capsys.readouterr().out == ""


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
        if not public(line)
    ]
    assert violations == []


def test_items_keep_the_shapes_the_run_loads() -> None:
    for it in DATA.items.values():
        if it.origin == "document":
            assert not MARKUP.search(it.text), it.id
        elif it.origin == "meeting":
            assert 20 <= len(it.turns) <= 60, it.id


def test_the_origins_a_run_loads_hold_the_pairs_lineage_recall_needs() -> None:
    # A run scores only pairs between the items it loads; every row is counted as verified.
    origins = tuple(b.LOADERS)
    items, _ = DATA.scored(origins)
    assert ds.origin_problems(items, DATA.gold, origins=origins, minimum=0, unchecked=()) == []


def test_at_least_ten_same_decision_groups_span_three_origins() -> None:
    group = ds._groups(DATA.gold)
    origins: dict[str, set[str]] = defaultdict(set)
    for g in DATA.gold:
        origins[group[g.ref]].add(ITEMS[g.item].origin)
    assert sum(len(o) >= 3 for o in origins.values()) >= 10


def test_a_quote_of_each_support_states_its_own_gold_decision_and_no_other() -> None:
    # A run places a quote at its text's first occurrence in the item, so a support whose text
    # occurs earlier there, or that overlaps another decision's support, would pair a mined
    # quote with the wrong gold decision.
    wrong = {
        (g.ref, n): stated
        for g in DATA.gold
        if DATA.items[g.item].origin in b.LOADERS
        for n, span in enumerate(g.support)
        if (stated := _stated_by_quote(DATA.items[g.item], span)) != [g.ref]
    }
    assert wrong == {}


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
