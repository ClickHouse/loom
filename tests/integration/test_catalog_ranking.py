"""How well `search.query`'s catalogue section finds the card a question asks for, with
a real embedder: fifty labelled cards (`tests/fixtures/catalog_cards.py`) are written
beside the running server and indexed, and each of a hundred labelled questions
(`tests/fixtures/catalog_card_questions.json`: 20 name a card exactly, 40 share its
words, 40 say it in other words) is asked with `sections: ["catalog"]`. The card is among
the first three hits of at least 90% of them and the first of at least 70%, and of every
question that names it. The per-class table is printed."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.catalog_cards import card_names, seed
from tests.integration import _in_process
from tests.integration._resources import past_rate_limit_sync, unique_org

pytestmark = pytest.mark.provider

QUESTIONS = Path(__file__).resolve().parents[1] / "fixtures" / "catalog_card_questions.json"
HIT_AT_3_MIN = 0.90
HIT_AT_1_MIN = 0.70
CLASSES = ("exact", "keyword", "paraphrase")


def test_the_card_a_question_asks_for_is_among_the_first_hits(
    control_plane_url: str,
    mint_test_token: Any,
    require_real_embedder: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import machines
    from server.knowledge.app import catalog_section

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    org, ns = unique_org("catalog-ranking"), "handbook"

    async def indexed() -> bool:
        await seed(org, ns)
        return await catalog_section.refresh_index(org, ns)

    assert _in_process.run(indexed)
    questions = json.loads(QUESTIONS.read_text())
    assert len(card_names()) == len(set(card_names())) == 50
    assert {q["expected"] for q in questions} <= set(card_names())
    sizes = {c: sum(q["class"] == c for q in questions) for c in CLASSES}
    assert sizes == {"exact": 20, "keyword": 40, "paraphrase": 40}
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="ranking")

    def ask(question: str) -> list[str]:
        body = {"org": org, "namespace": ns, "query": question, "sections": ["catalog"]}
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{control_plane_url}/v1/search.query",
                json=body,
                headers={"Authorization": f"Bearer {reader}"},
                timeout=60,
            )
        )
        assert r.status_code == 200, r.text[:300]
        return [h["name"] for h in r.json()["catalog"]["results"]]

    at1: dict[str, list[bool]] = defaultdict(list)
    at3: dict[str, list[bool]] = defaultdict(list)
    missed: list[tuple[str, str, list[str]]] = []
    for q in questions:
        names = ask(q["question"])
        at1[q["class"]].append(names[:1] == [q["expected"]])
        at3[q["class"]].append(q["expected"] in names[:3])
        if q["expected"] not in names[:1]:
            missed.append((q["question"], q["expected"], names[:3]))

    every1 = [hit for hits in at1.values() for hit in hits]
    every3 = [hit for hits in at3.values() for hit in hits]
    print(f"\n{'class':<12}{'n':>4}{'Hit@1':>8}{'Hit@3':>8}")
    for label, one, three in (
        *((c, at1[c], at3[c]) for c in CLASSES),
        ("all", every1, every3),
    ):
        print(f"{label:<12}{len(one):>4}{_rate(one):>8.2f}{_rate(three):>8.2f}")
    assert all(at1["exact"]), missed
    assert _rate(every3) >= HIT_AT_3_MIN, missed
    assert _rate(every1) >= HIT_AT_1_MIN, missed


def _rate(hits: list[bool]) -> float:
    return sum(hits) / len(hits)
