"""Corpus, scoring and reply parsing of bench/local_relation_extraction.py (no model)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import types

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import local_relation_extraction as lre

E = lre.Entity
RESULTS = pathlib.Path(__file__).resolve().parent / "results"


def _committed(run: str) -> pathlib.Path:
    return RESULTS / f"local_relation_extraction_{run}.json"


def _note(text: str, entities: list[lre.Entity], relations: list[lre.Relation]) -> lre.Note:
    return lre.Note("n", "plain", text, tuple(entities), tuple(relations))


TEXT = "checkout-api depends on ledger-db."
API, DB = E(0, 12, "service"), E(24, 33, "datastore")
GOLD = _note(TEXT, [API, DB], [lre.Relation(API, "depends_on", DB)])


def test_the_committed_fixture_is_what_the_templates_generate() -> None:
    generated = [lre.note_to_json(n) for n in lre.generate()]
    committed = [json.loads(line) for line in lre.FIXTURE.read_text().splitlines()]
    assert committed == generated


def test_every_label_is_a_span_of_its_note_and_fits_the_declared_types() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    assert {n.category for n in notes} == set(lre.CATEGORIES)
    assert len({n.text for n in notes}) == len(notes)
    for raw, note in zip(lre.FIXTURE.read_text().splitlines(), notes, strict=True):
        for entity in json.loads(raw)["entities"]:
            assert note.text[entity["start"] : entity["end"]] == entity["text"]
            assert entity["type"] in lre.ENTITY_TYPES
        assert all(lre.signature_allows(r) for r in note.relations)
        if note.category == "undeclared":
            assert not note.relations


def test_a_word_that_names_no_entity_fits_its_sentence() -> None:
    fits = {"is deployed to ": lre._DEPLOY_TARGETS, "is written in ": lre._LANGUAGES}
    notes = lre.generate()
    for phrase, pool in fits.items():
        found = [n.text for n in notes if phrase in n.text]
        assert found, f"no note says {phrase!r}"
        for text in found:
            assert text.split(phrase)[1].rstrip(".") in pool, text


def test_exact_candidates_need_no_correction() -> None:
    c = lre.score_note(GOLD, lre.Extraction(list(GOLD.entities), list(GOLD.relations)))
    assert (c.entity_tp, c.relation_tp, c.corrections) == (2, 1, 0)
    assert lre.summarize(c)["span_accuracy"] == 1.0


def test_a_reversed_relation_is_one_wrong_direction_and_one_correction() -> None:
    reversed_ = lre.Relation(E(0, 12, "datastore"), "depends_on", E(24, 33, "service"))
    wrong_types = lre.score_note(GOLD, lre.Extraction([], [reversed_]))
    assert wrong_types.wrong_direction == 0, "endpoint types differ: not the labeled relation"

    two_services = _note(
        "cart-service depends on rate-limiter.",
        [E(0, 12, "service"), E(24, 36, "service")],
        [lre.Relation(E(0, 12, "service"), "depends_on", E(24, 36, "service"))],
    )
    flipped = lre.Relation(E(24, 36, "service"), "depends_on", E(0, 12, "service"))
    c = lre.score_note(two_services, lre.Extraction(list(two_services.entities), [flipped]))
    assert (c.relation_fp, c.relation_fn, c.wrong_direction, c.corrections) == (1, 1, 1, 1)


def test_a_wrong_boundary_costs_span_accuracy_not_the_relation() -> None:
    short = E(0, 8, "service")
    got = lre.Extraction([short, DB], [lre.Relation(short, "depends_on", DB)])
    c = lre.score_note(GOLD, got)
    assert (c.entity_tp, c.entity_fp, c.entity_fn) == (1, 1, 1)
    assert (c.span_exact, c.span_overlap, c.relation_tp, c.corrections) == (1, 2, 1, 1)


def test_a_skipped_note_scores_as_no_candidates_and_lowers_coverage() -> None:
    c = lre.score_note(GOLD, None)
    assert (c.answered, c.entity_fn, c.relation_fn, c.corrections) == (0, 2, 1, 3)
    assert lre.summarize(c)["coverage"] == 0.0


def test_the_rules_arm_drops_a_negated_dependency() -> None:
    arm = lre.RulesArm()
    assert arm.extract("Checkout-api no longer depends on ledger-db.").relations == []
    kept = arm.extract("The payments team owns checkout-api.").relations
    assert [(r.head.type, r.type, r.tail.type) for r in kept] == [("service", "owned_by", "team")]


def test_a_chat_reply_becomes_spans_and_drops_what_the_note_does_not_hold() -> None:
    reply = (
        'Here you go: {"entities": [{"text": "Checkout-API", "type": "service"},'
        ' {"text": "ledger-db", "type": "datastore"}, {"text": "billing", "type": "service"},'
        ' {"text": "ledger-db", "type": "region"}],'
        ' "relations": [{"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"},'
        ' {"head": "ledger-db", "type": "depends_on", "tail": "checkout-api"},'
        ' {"head": "checkout-api", "type": "deployed_to", "tail": "ledger-db"}]}'
    )
    got = lre.parse_chat_reply(TEXT, reply)
    assert got.entities == [API, DB]
    assert got.relations == [lre.Relation(API, "depends_on", DB)]


def test_a_span_model_answer_becomes_spans_and_drops_untyped_or_undeclared_relations() -> None:
    def span(start: int, end: int) -> dict[str, object]:
        return {"text": TEXT[start:end], "start": start, "end": end}

    found = {
        "entities": {
            "service": [span(0, 12)],
            "datastore": [span(24, 33)],
            "region": [span(0, 12)],
        },
        "relation_extraction": {
            "depends_on: a service depends on another service or datastore": [
                {"head": span(0, 12), "tail": span(24, 33)},
                {"head": span(0, 12), "tail": span(13, 23)},
            ],
            "depends_on": [],
            "owned_by": [{"head": span(24, 33), "tail": span(0, 12)}],
            "deployed_to": [{"head": span(0, 12), "tail": span(24, 33)}],
        },
    }
    got = lre.parse_span_output(TEXT, found)
    assert got.entities == [API, DB]
    assert got.relations == [lre.Relation(API, "depends_on", DB)]
    assert got.untyped_endpoint_relations == 1, "the pair whose tail is typed nowhere"


UNLISTED_TAIL = json.dumps(
    {
        "entities": [{"text": "checkout-api", "type": "service"}],
        "relations": [
            {"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"},
            {"head": "checkout-api", "type": "depends_on", "tail": "orders-postgres"},
            {"head": "checkout-api", "type": "deployed_to", "tail": "ledger-db"},
        ],
    }
)


def test_a_chat_relation_whose_endpoint_is_listed_as_no_entity_is_dropped_and_counted() -> None:
    got = lre.parse_chat_reply(TEXT, UNLISTED_TAIL)
    assert got.entities == [API] and got.relations == []
    # Only the declared relation whose unlisted endpoint the note holds: `orders-postgres`
    # is not in the note and `deployed_to` is not a declared relation.
    assert got.untyped_endpoint_relations == 1
    listed = lre.parse_chat_reply(
        TEXT, UNLISTED_TAIL.replace("}],", '}, {"text": "ledger-db", "type": "datastore"}],', 1)
    )
    assert listed.relations == [lre.Relation(API, "depends_on", DB)]
    assert listed.untyped_endpoint_relations == 0


def test_a_span_relation_whose_endpoint_is_listed_as_no_entity_is_dropped_and_counted() -> None:
    head = {"text": "checkout-api", "start": 0, "end": 12}
    tail = {"text": "ledger-db", "start": 24, "end": 33}
    found = {
        "entities": {"service": [head]},
        "relation_extraction": {
            "depends_on": [{"head": head, "tail": tail}],
            "deployed_to": [{"head": head, "tail": tail}],
        },
    }
    got = lre.parse_span_output(TEXT, found)
    assert got.entities == [API] and got.relations == []
    assert got.untyped_endpoint_relations == 1


def test_a_model_arm_reports_the_relations_it_dropped_for_an_untyped_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def model_server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": UNLISTED_TAIL}}]})

    chat = lre.ChatArm("http://model.test/v1", "m", 5)
    chat._client = httpx.Client(transport=httpx.MockTransport(model_server))
    monkeypatch.setattr(lre, "build_arm", lambda name, notes, args: chat)
    result = lre.run_arm("chat", [GOLD, GOLD], argparse.Namespace())
    assert result["untyped_endpoint_relations"] == 2
    assert (result["relation_recall"], result["relation_false_positives"]) == (0.0, 0)

    head = {"text": "checkout-api", "start": 0, "end": 12}
    tail = {"text": "ledger-db", "start": 24, "end": 33}
    found = {
        "entities": {"service": [head]},
        "relation_extraction": {"depends_on": [{"head": head, "tail": tail}]},
    }
    spans = lre.SpansArm("model", 0.5)
    spans._model = types.SimpleNamespace(extract=lambda text, schema, **kw: found)
    spans.extract(TEXT)
    assert spans.extra["untyped_endpoint_relations"] == 1

    # Loom stated writes the span model's candidates, so it reports what that answer lost.
    stated = lre.LoomStatedArm([GOLD], "http://loom.test", "run", spans)
    stated._post = lambda op, body: {"rows": []}
    stated.extract(TEXT)
    assert stated.extra["untyped_endpoint_relations"] == 1


def test_an_arm_whose_model_cannot_be_loaded_is_reported_unavailable() -> None:
    args = argparse.Namespace(
        chat_base_url="http://127.0.0.1:9", chat_model="", chat_timeout_s=1, chat_token_env=""
    )
    result = lre.run_arm("chat", [GOLD], args)
    assert result == {
        "arm": "chat",
        "available": False,
        "reason": "no --chat-model",
        "coverage": 0.0,
    }
    assert "unavailable: no --chat-model" in lre.render_report([result])


def test_every_negation_in_the_fixture_labels_the_relation_it_denies() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    denying = [n for n in notes if n.denied]
    assert {n.negation for n in denying} == set(lre.NEGATION_FORMS)
    assert all(n.negation for n in notes if n.category == "negated")
    for note in denying:
        assert note.negation in note.text or note.negation == "owned by X, not Y"
        for rel in note.denied:
            assert {rel.head, rel.tail} <= set(note.entities) and lre.signature_allows(rel)
        assert not set(note.denied) & set(note.relations)


class _DenyingArm:
    """States every labeled and every denied relation, as a model that ignores negation would,
    plus one relation that is wrong but not denied."""

    in_process = True
    version = "test"

    def __init__(self, notes: list[lre.Note]) -> None:
        self._by_text = {n.text: n for n in notes}

    def load(self) -> None:
        pass

    def extract(self, text: str) -> lre.Extraction:
        note = self._by_text[text]
        head = note.entities[0]
        unrelated = lre.Relation(head, "depends_on", lre.Entity(head.start, head.end, "datastore"))
        return lre.Extraction(list(note.entities), [*note.relations, *note.denied, unrelated])


def test_only_denied_relations_count_as_wrong_edges_by_wording(monkeypatch) -> None:
    one_per_form = {n.negation: n for n in lre.generate() if n.denied}
    notes = [*one_per_form.values(), GOLD]
    monkeypatch.setattr(lre, "build_arm", lambda name, notes, args: _DenyingArm(notes))
    result = lre.run_arm("spans", notes, argparse.Namespace())
    assert result["denied_relations_extracted"] == dict.fromkeys(lre.NEGATION_FORMS, 1)
    report = lre.render_report([result])
    assert "Denied relations extracted (wrong graph edges), by wording:" in report
    assert "| spans | " + " | ".join(["1"] * len(lre.NEGATION_FORMS)) + " |" in report


def test_a_denied_relation_counts_whatever_type_its_endpoints_are_given() -> None:
    note = next(n for n in lre.generate() if n.denied)
    denied = note.denied[0]
    retyped = lre.Relation(
        denied.head, denied.type, lre.Entity(denied.tail.start, denied.tail.end, "other")
    )
    assert lre.denied_extracted(note, lre.Extraction([], [retyped])) == 1
    flipped = lre.Relation(denied.tail, denied.type, denied.head)
    assert lre.denied_extracted(note, lre.Extraction([], [flipped])) == 0


def test_a_chat_reply_that_opens_with_an_empty_object_is_read_from_the_answer_after_it() -> None:
    reply = '{}\n{"entities": [{"text": "checkout-api", "type": "service"}], "relations": []}'
    assert lre.parse_chat_reply(TEXT, reply).entities == [API]


def test_a_short_name_listed_first_leaves_the_longer_name_its_span() -> None:
    text = "cart depends on cart-service."
    reply = json.dumps(
        {
            "entities": [
                {"text": "cart", "type": "service"},
                {"text": "cart-service", "type": "service"},
            ]
        }
    )
    assert lre.parse_chat_reply(text, reply).entities == [E(0, 4, "service"), E(16, 28, "service")]


def test_a_brace_in_the_prose_around_a_chat_answer_does_not_skip_the_note() -> None:
    answer = '{"entities": [{"text": "checkout-api", "type": "service"}]}'
    assert lre.parse_chat_reply(TEXT, "Types: {service}. " + answer).entities == [API]


def _fact(subject: str, relation: str, obj: str) -> dict[str, object]:
    return {"subject": subject, "relation": relation, "object": obj}


OWNED = _note(
    "The payments team owns cart-service, which depends on ledger-db.",
    [E(4, 17, "team"), E(23, 35, "service"), E(54, 63, "datastore")],
    [],
)
TEAM, CART, LEDGER = OWNED.entities


def test_a_loom_triple_becomes_a_declared_relation_between_the_stated_entities() -> None:
    got = lre.parse_loom_facts(
        OWNED.text,
        OWNED.entities,
        [
            _fact("payments team", "own", "cart_service"),
            _fact("cart-service", "depend_on", "ledger_db"),
        ],
    )
    assert got.relations == [
        lre.Relation(CART, "owned_by", TEAM),
        lre.Relation(CART, "depends_on", LEDGER),
    ]
    assert got.entities == [TEAM, CART, LEDGER]
    backs = lre.parse_loom_facts(
        OWNED.text, OWNED.entities, [_fact("ledger-db", "back", "cart-service")]
    )
    assert backs.relations == [lre.Relation(CART, "depends_on", LEDGER)]
    spaced = lre.parse_loom_facts(
        OWNED.text, OWNED.entities, [_fact("cart service", "depend_on", "ledger db")]
    )
    assert spaced.relations == [lre.Relation(CART, "depends_on", LEDGER)]
    text = "cart_service depends on ledger_db."
    cart, ledger = E(0, 12, "service"), E(24, 33, "datastore")
    for subject, obj in (("cart-service", "ledger db"), ("cart service", "ledger-db")):
        got = lre.parse_loom_facts(text, [cart, ledger], [_fact(subject, "depend_on", obj)])
        assert got.relations == [lre.Relation(cart, "depends_on", ledger)]


def test_a_loom_triple_of_another_relation_or_naming_no_stated_entity_is_dropped() -> None:
    got = lre.parse_loom_facts(
        OWNED.text,
        OWNED.entities,
        [
            _fact("cart-service", "deploy_to", "ledger-db"),
            _fact("billing", "own_by", "payments team"),
        ],
    )
    assert got == lre.Extraction([], [])


def test_a_stored_name_takes_the_span_and_type_of_the_stated_entity_it_names() -> None:
    text = "Audit-postgres is owned by the risk team."
    stated = [E(0, 14, "service"), E(31, 40, "team")]
    got = lre.parse_loom_facts(text, stated, [_fact("audit-postgre", "own_by", "risk team")])
    assert got.relations == [lre.Relation(*stated[:1], "owned_by", stated[1])]


def test_a_declared_triple_the_parse_rejects_is_counted_and_read_reversed() -> None:
    owned = _note(OWNED.text, list(OWNED.entities), [lre.Relation(CART, "owned_by", TEAM)])
    rows = [
        _fact("payments team", "own_by", "cart-service"),
        _fact("cart-service", "depend_on", "ledger-db"),
        _fact("cart-service", "deploy_to", "ledger-db"),
    ]
    assert lre.rejected_rows(owned, owned.entities, rows) == {
        "declared": 2,
        "rejected": 1,
        "reversed": 1,
    }


def test_stated_relations_are_written_as_the_note_words_them() -> None:
    rel = lre.Relation(CART, "owned_by", TEAM)
    assert lre.stated_facts(OWNED.text, [rel]) == [["cart-service", "owned_by", "payments team"]]


def test_a_stored_name_is_read_as_the_stated_entity_it_spells_whose_type_fits_the_relation() -> (
    None
):
    text = "The billing team owns billing."
    team, billing = E(4, 16, "team"), E(22, 29, "service")
    stated = [team, E(4, 11, "service"), E(22, 29, "datastore"), billing]
    got = lre.parse_loom_facts(text, stated, [_fact("billing", "own_by", "billing team")])
    assert got.relations == [lre.Relation(E(22, 29, "datastore"), "owned_by", team)]


def test_a_relation_read_back_between_the_same_names_is_not_lost() -> None:
    text = "The atlas team owns atlas."
    team = E(4, 14, "team")
    written = lre.Relation(E(4, 9, "service"), "owned_by", team)
    back = lre.Relation(E(20, 25, "datastore"), "owned_by", team)
    assert lre.lost_in_graph(text, [written], [back]) == []
    assert lre.lost_in_graph(text, [written], []) == [written]


def test_each_step_of_a_source_s_life_passes_only_when_the_graph_holds_what_it_states() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    both = [
        _fact("payments team", "own", "cart-service"),
        _fact("cart-service", "depend_on", "ledger-db"),
    ]
    reads = {
        "set": (both, ["ledger-db", "payments team"]),
        "revise_at_once": (both, ["ledger-db", "payments team"]),
        "revise": (both[1:], ["ledger-db"]),
        "delete": (both[1:], ["ledger-db"]),
        "erase": ([], []),
    }
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {
        "set": True,
        "revise_at_once": False,
        "revise": True,
        "revise_walk": True,
        "delete": False,
        "delete_walk": False,
        "erase": True,
    }
    reads["revise"] = (both[1:], ["ledger-db", "payments team"])
    assert not lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)["revise_walk"]


def test_a_delete_is_judged_on_the_listing_and_on_the_walk_apart() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    kept = [_fact("cart-service", "depend_on", "ledger-db")]
    reads = {"delete": ([], ["ledger-db"]), "erase": ([], ["ledger-db"])}
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {"delete": True, "delete_walk": False, "erase": False}
    reads = {"delete": (kept, []), "erase": ([], [])}
    verdict = lre.judge_retire(OWNED.text, [owned, depends], [owned], reads)
    assert verdict == {"delete": False, "delete_walk": True, "erase": True}


def test_a_walk_read_with_its_hops_is_judged_as_its_names_are() -> None:
    owned, depends = lre.Relation(CART, "owned_by", TEAM), lre.Relation(CART, "depends_on", LEDGER)
    kept = [_fact("cart-service", "depend_on", "ledger-db")]
    names = {
        "revise": (kept, ["depend", "ledger-db", "payments team"]),
        "delete": (kept, ["depend", "ledger-db", "payments team"]),
    }
    hops = {
        step: (rows, {"depend": 1, "ledger-db": 1, "payments team": 2})
        for step, (rows, _) in names.items()
    }
    by_name = lre.judge_retire(OWNED.text, [owned, depends], [owned], names)
    assert lre.judge_retire(OWNED.text, [owned, depends], [owned], hops) == by_name
    assert by_name == {"revise": True, "revise_walk": False, "delete": False, "delete_walk": False}

    def hop(nodes: object) -> int | None:
        return lre.dropped_endpoint_hop(OWNED.text, [owned, depends], [owned], nodes)

    assert hop(hops["revise"][1]) == 2
    assert hop({"ledger-db": 1}) is None, "the walk does not reach the dropped endpoint"
    assert hop(names["revise"][1]) is None, "a walk stored as names holds no hop"


def test_a_graph_read_keeps_the_hop_of_each_node_of_the_walk() -> None:
    sent: list[tuple[str, dict[str, object]]] = []

    def post(op: str, body: dict[str, object]) -> dict[str, object]:
        sent.append((op, body))
        if op == "facts.list":
            return {"rows": [_fact("cart-service", "depend_on", "ledger-db")]}
        return {
            "nodes": [
                {"entity": "ledger-db", "hop": 1, "cumulative_weight": 1.0},
                {"entity": "payments team", "hop": 2, "cumulative_weight": 0.5},
            ]
        }

    rows, nodes = lre._read_graph(types.SimpleNamespace(_post=post), "ns", "cart-service")
    assert rows == [_fact("cart-service", "depend_on", "ledger-db")]
    assert nodes == {"ledger-db": 1, "payments team": 2}
    assert list(nodes) == ["ledger-db", "payments team"], "the walk's order"
    assert sent[1] == ("facts.traverse", {"namespace": "ns", "seed_entity": "cart-service"})


HEALTH = {
    "status": "ok",
    "version": "9.8.7",
    "build_commit": "abc1234",
    "llm_provider": "fake",
    "llm_model": "fake-llm",
    "embedding_model": "fake-ngram-1024",
    "embedding_dim_configured": 1024,
    "embedding_dim_probed": 1024,
    "instance": "bench-host-1:4242",
    "instance_label": "iso:1:7790",
}
_LEMMA = {"owned_by": "own_by", "depends_on": "depend_on"}


class _FakeLoom:
    """A Loom server over a mock transport. A stated relation comes back lemmatised, a
    revision replaces the relations, a delete keeps them and an erasure empties the
    namespace. The walk reaches an entity a live relation names at hop 1 and any other
    stated entity at hop 2. `refuse` maps an op to the 503s it answers first, and
    `interrupt` names the namespace whose write stops the run as Ctrl-C does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.tokens: set[str | None] = set()
        self.refuse: dict[str, int] = {}
        self.interrupt = ""
        self._rows: dict[str, list[dict[str, object]]] = {}
        self._entities: dict[str, list[str]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op == "health":
            return httpx.Response(200, json=HEALTH)
        body = json.loads(request.content)
        self.calls.append((op, body))
        self.tokens.add(request.headers.get("authorization"))
        if op in ("memory.set", "memory.set_from_messages") and (
            body["namespace"] == self.interrupt
        ):
            raise KeyboardInterrupt
        if self.refuse.get(op):
            self.refuse[op] -= 1
            return httpx.Response(503, json={"code": "ADMISSION_CONTENDED"})
        return httpx.Response(200, json=self._answer(op, body))

    def _answer(self, op: str, body: dict[str, object]) -> dict[str, object]:
        namespace = str(body.get("namespace") or body.get("memory_id") or body.get("scope_value"))
        rows = self._rows.setdefault(namespace, [])
        if op in ("memory.set", "memory.update_by_id"):
            rows[:] = [_fact(s, _LEMMA[r], o) for s, r, o in body["relations"]]
            self._entities.setdefault(namespace, list(body.get("entities") or []))
            return {"memory_id": namespace}
        if op == "erasure.request":
            rows.clear()
            self._entities.pop(namespace, None)
            return {"status": "completed"}
        if op == "facts.list":
            return {"rows": list(rows)}
        if op == "facts.traverse":
            linked = {r["object"] for r in rows}
            reached = [e for e in self._entities.get(namespace, []) if e != body["seed_entity"]]
            nodes = [{"entity": e, "hop": 1 if e in linked else 2} for e in reached]
            return {"nodes": sorted(nodes, key=lambda n: n["hop"])}
        if op == "memory.set_from_messages":
            return {"llm_provider": "write-provider", "llm_model": "write-model"}
        return {}


@pytest.fixture
def loom(monkeypatch: pytest.MonkeyPatch) -> _FakeLoom:
    """Every `httpx.Client` the harness opens talks to one fake server, with no waiting. No
    namespace is remembered from another test: a block erases on exit only the names first
    remembered inside it."""
    server, client = _FakeLoom(), httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(server), **kw)
    )
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(lre._bench_namespaces(), "_MINTED", [])
    return server


def _loom_args(**over: object) -> argparse.Namespace:
    args = {
        "loom_url": "http://loom.test",
        "loom_run": "run",
        "loom_org": "default",
        "keep_namespaces": False,
        "settle_s": 0.0,
    }
    return argparse.Namespace(**{**args, **over})


def _multi(count: int) -> list[lre.Note]:
    return [n for n in lre.load_notes(lre.FIXTURE) if n.category == "multi"][:count]


def _erasures(server: _FakeLoom) -> list[dict[str, object]]:
    return [body for op, body in server.calls if op == "erasure.request"]


def test_the_retirement_check_records_each_step_s_verdict_and_the_walk_s_hops(
    loom: _FakeLoom,
) -> None:
    (note,) = _multi(1)
    report = lre.check_retire([note], _loom_args())
    assert list(report) == ["settle_s", "instrument", "check_retire"]
    # The namespace is registered as bench before its first write. The note's last step
    # erases it, and the purging erasure the check sends when it ends names it again.
    (first, registered), (second, wrote) = loom.calls[:2]
    assert (first, second) == ("namespace.register", "memory.set")
    assert registered["namespace"] == wrote["namespace"] == f"run-retire-{note.id}"
    assert [body["scope_type"] for body in _erasures(loom)] == ["namespace", "namespace_list"]
    (entry,) = report["check_retire"]
    assert list(entry)[:2] == ["note", "erasure"] and list(entry)[-1] == "reads"
    verdict = {step: entry[step] for step in lre.RETIRE_STEPS}
    assert verdict == {
        "set": True,
        "revise_at_once": True,
        "revise": True,
        "revise_walk": False,
        "delete": False,
        "delete_walk": False,
        "erase": True,
    }
    dropped, kept = (
        note.text[r.tail.start : r.tail.end] for r in (note.relations[0], note.relations[1])
    )
    assert entry["reads"]["set"]["traverse"] == {dropped: 1, kept: 1}
    assert entry["reads"]["revise"]["traverse"] == {kept: 1, dropped: 2}
    assert entry["revise_walk_hop"] == 2
    assert entry["reads"]["erase"] == {"triples": [], "traverse": {}}


INSTRUMENT = {
    "server_version": "9.8.7",
    "embedding_model": "fake-ngram-1024",
    "embedding_dim": 1024,
    "llm_model": "fake-llm",
    "llm_provider": "fake",
    "build_commit": "abc1234",
}


def test_a_loom_result_names_its_server_s_build_and_never_its_host(loom: _FakeLoom) -> None:
    assert lre.server_instrument(HEALTH) == INSTRUMENT
    assert lre.server_instrument({})["server_version"] == ""

    result = lre.run_arm("loom-extract", [GOLD], _loom_args())
    assert result["instrument"] == INSTRUMENT
    assert result["version"] == "loom write-provider:write-model", "the write's own model"
    report = lre.check_retire(_multi(1), _loom_args(settle_s=0.5))
    assert (report["settle_s"], report["instrument"]) == (0.5, INSTRUMENT)
    for stored in (json.dumps(result), json.dumps(report)):
        assert "instance" not in stored and "bench-host-1" not in stored and "iso:1" not in stored


def test_a_write_the_server_refuses_with_a_5xx_is_retried_and_the_check_goes_on(
    loom: _FakeLoom,
) -> None:
    loom.refuse = {"memory.set": 2, "memory.update_by_id": 1, "memory.delete": 1}
    (entry,) = lre.check_retire(_multi(1), _loom_args())["check_retire"]
    assert (entry["set"], entry["revise"], entry["erase"]) == (True, True, True)
    sent = [op for op, _ in loom.calls]
    writes = ("memory.set", "memory.update_by_id", "memory.delete")
    assert [sent.count(op) for op in writes] == [3, 2, 2]
    assert [body["scope_type"] for body in _erasures(loom)] == ["namespace", "namespace_list"]
    # Three requests a write, no more: a server that keeps refusing ends the check. The
    # erasure on the way out is sent once, after them.
    loom.calls.clear()
    loom.refuse = {"erasure.request": 3}
    with pytest.raises(httpx.HTTPStatusError, match="503"):
        lre.check_retire(_multi(1), _loom_args(loom_run="again"))
    scopes = [body["scope_type"] for body in _erasures(loom)]
    assert scopes == ["namespace", "namespace", "namespace", "namespace_list"]


def test_a_retirement_check_that_fails_or_is_interrupted_erases_the_namespaces_it_registered(
    loom: _FakeLoom,
) -> None:
    first, second = _multi(2)
    loom.interrupt = f"cut-retire-{second.id}"
    with pytest.raises(KeyboardInterrupt):
        lre.check_retire([first, second], _loom_args(loom_run="cut"))
    # The first note's last step erased its namespace. The second was registered and never
    # reached that step: one purging erasure on the way out names both.
    own, on_exit = _erasures(loom)
    assert (own["scope_type"], own["scope_value"]) == ("namespace", f"cut-retire-{first.id}")
    assert on_exit["scope_type"] == "namespace_list" and on_exit["external"] is False
    assert json.loads(on_exit["scope_value"]) == {
        "namespaces": [f"cut-retire-{first.id}", f"cut-retire-{second.id}"],
        "purge": True,
    }
    assert loom.calls[-1] == ("erasure.request", on_exit), "after the interrupt"

    # A read is sent once, so a refused one ends the check: its namespace is erased too.
    loom.calls.clear()
    loom.refuse = {"facts.list": 1}
    with pytest.raises(httpx.HTTPStatusError, match="503"):
        lre.check_retire([first], _loom_args(loom_run="fails"))
    (on_exit,) = _erasures(loom)
    assert json.loads(on_exit["scope_value"])["namespaces"] == [f"fails-retire-{first.id}"]


def test_the_retirement_table_prints_every_step_and_how_many_notes_pass_it(
    loom: _FakeLoom,
) -> None:
    results = lre.check_retire(_multi(2), _loom_args())["check_retire"]
    table = lre.render_retire(results).splitlines()
    assert table[0] == (
        "| note | set | revise_at_once | revise | revise_walk | delete | delete_walk | erase |"
    )
    assert table[2] == "| multi-001 | pass | pass | pass | FAIL | FAIL | FAIL | pass |"
    assert table[4] == "| passing | 2/2 | 2/2 | 2/2 | 0/2 | 0/2 | 0/2 | 2/2 |"
    assert table[-1].endswith("hop 2: 2")
    # An erasure still running at the read is not a failed one: its status stands in the cell
    # and the note leaves that step's count.
    results[1] = {**results[1], "erasure": "in_progress", "erase": False}
    table = lre.render_retire(results).splitlines()
    assert table[3].endswith("| FAIL | in_progress |")
    assert table[4].endswith("| 0/2 | 1/1 |")


def test_the_chat_arm_sends_a_credential_only_when_one_is_named_for_its_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str | None] = []

    def model_server(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setenv("OPENAI_API_KEY", "provider-key")
    monkeypatch.setenv("CHAT_TOKEN", "endpoint-key")
    for token_env, header in (("", None), ("CHAT_TOKEN", "Bearer endpoint-key")):
        arm = lre.ChatArm("http://model.test/v1", "m", 5, token_env)
        arm._client = httpx.Client(transport=httpx.MockTransport(model_server))
        arm.load()  # the warm-up request
        arm.extract(TEXT)
        assert sent == [header, header]
        sent.clear()


def test_loom_arms_in_one_invocation_write_and_read_namespaces_of_their_own() -> None:
    graph: dict[str, list[dict[str, object]]] = {}
    sent: list[tuple[str, str]] = []
    registered: list[dict[str, object]] = []

    def server(op: str, body: dict[str, object]) -> dict[str, object]:
        sent.append((op, str(body["namespace"])))
        if op == "namespace.register":
            registered.append(body)
            return {}
        rows = graph.setdefault(str(body["namespace"]), [])
        if op == "facts.list":
            return {"rows": list(rows)}
        rows.append(_fact("cart-service", "depend_on", "ledger-db"))
        return {"llm_provider": "fake", "llm_model": "fake"}

    depends = lre.Relation(CART, "depends_on", LEDGER)
    spans = types.SimpleNamespace(
        extract=lambda text: lre.Extraction(list(OWNED.entities), [depends])
    )
    arms = [
        lre.LoomExtractArm([OWNED], "http://loom.test", "run"),
        lre.LoomStatedArm([OWNED], "http://loom.test", "run", spans),
    ]
    for arm in arms:
        arm._post = server
        assert arm.extract(OWNED.text).relations == [depends]
    assert sorted(graph) == ["run-loom-extract-n", "run-loom-stated-n"]
    assert [len(rows) for rows in graph.values()] == [1, 1]
    # Each namespace is registered as a bench namespace before the arm's first write to it.
    assert sent == [
        ("namespace.register", "run-loom-extract-n"),
        ("memory.set_from_messages", "run-loom-extract-n"),
        ("facts.list", "run-loom-extract-n"),
        ("namespace.register", "run-loom-stated-n"),
        ("memory.set", "run-loom-stated-n"),
        ("facts.list", "run-loom-stated-n"),
    ]
    for body in registered:
        assert (body["org"], body["kind"], body["traffic_class"]) == ("default", "bench", "bench")
        assert "capture_generation_io" not in body, "the arm asks no question"


def test_a_loom_arm_erases_the_namespaces_it_registered_when_it_ends_or_is_interrupted(
    loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "bench-key")
    notes = [GOLD, lre.Note("m", "plain", OWNED.text, OWNED.entities, ())]

    result = lre.run_arm("loom-extract", notes, _loom_args(loom_run="ends", loom_org="acme"))
    assert result["coverage"] == 1.0
    assert loom.tokens == {"Bearer bench-key"}
    assert {body["org"] for _, body in loom.calls} == {"acme"}
    (erasure,) = _erasures(loom)
    assert erasure["scope_type"] == "namespace_list" and erasure["external"] is False
    assert json.loads(erasure["scope_value"]) == {
        "namespaces": ["ends-loom-extract-n", "ends-loom-extract-m"],
        "purge": True,
    }
    assert loom.calls[-1] == ("erasure.request", erasure), "after the last note"

    loom.calls.clear()
    loom.interrupt = "stops-loom-extract-m"
    with pytest.raises(KeyboardInterrupt):
        lre.run_arm("loom-extract", notes, _loom_args(loom_run="stops"))
    (erasure,) = _erasures(loom)
    assert json.loads(erasure["scope_value"])["namespaces"] == [
        "stops-loom-extract-n",
        "stops-loom-extract-m",
    ]


def test_keep_namespaces_registers_a_loom_arm_s_namespaces_to_stay_and_erases_none(
    loom: _FakeLoom,
) -> None:
    lre.run_arm("loom-extract", [GOLD], _loom_args(loom_run="kept", keep_namespaces=True))
    (registered,) = [body for op, body in loom.calls if op == "namespace.register"]
    assert (registered["kind"], registered["traffic_class"]) == ("memory", "bench")
    assert _erasures(loom) == []


def test_each_arm_s_process_is_given_the_org_and_whether_to_keep_its_namespaces() -> None:
    args = _loom_args(
        dataset=lre.FIXTURE,
        span_model="m",
        threshold=0.5,
        chat_base_url="http://model.test/v1",
        chat_model="",
        chat_timeout_s=1.0,
        chat_token_env="",
        loom_org="acme",
    )
    argv = lre._child_argv("loom-extract", "result.json", args)
    assert argv[argv.index("--loom-org") + 1] == "acme" and "--keep-namespaces" not in argv
    args.keep_namespaces = True
    assert lre._child_argv("loom-extract", "result.json", args)[-1] == "--keep-namespaces"


def test_a_run_file_names_its_dataset_by_its_path_in_the_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lre, "run_arms", lambda names, args: [])
    monkeypatch.chdir(tmp_path)  # wherever the run starts from
    out, outside = tmp_path / "run.json", tmp_path / "notes.jsonl"

    def named(*argv: str) -> str:
        monkeypatch.setattr(sys, "argv", ["lre", "--out", str(out), *argv])
        assert lre.main() == 0
        return json.loads(out.read_text())["dataset"]

    # The default is an absolute path, under the directory the repository is checked out in.
    assert named() == "bench/fixtures/service_notes.jsonl"
    sample = lre.FIXTURE.parents[1] / "out" / "sample60.jsonl"
    assert named("--dataset", str(sample)) == "bench/out/sample60.jsonl"
    assert named("--dataset", str(outside)) == str(outside), "outside the repository: as given"


def _stored_chat_arm(notes: list[lre.Note], replies: list[str]) -> dict[str, object]:
    """A chat arm's result as a run stores it, with scores that say the parser read nothing."""
    stale = lre.quality_fields(notes, [None] * len(notes))
    return {
        "arm": "chat",
        "available": True,
        "version": "m",
        **stale,
        "skipped": [f"{n.id}: stale" for n in notes],
        "notes_per_s": 0.5,
        "cold_start_s": 3.0,
        "cpu_s_per_note": None,
        "peak_rss_mb": None,
        "chat_replies": replies,
    }


def test_a_rescore_recomputes_what_the_stored_replies_decide_and_keeps_what_was_measured() -> None:
    answer = json.dumps(
        {
            "entities": [
                {"text": "checkout-api", "type": "service"},
                {"text": "ledger-db", "type": "datastore"},
            ],
            "relations": [{"head": "checkout-api", "type": "depends_on", "tail": "ledger-db"}],
        }
    )
    notes = [lre.Note(i, "plain", GOLD.text, GOLD.entities, GOLD.relations) for i in "nmo"]
    stored = _stored_chat_arm(notes, [answer, "no object here", UNLISTED_TAIL])
    report = {"dataset": "d", "hardware": {"cpus": 8}, "arms": [stored]}
    rescored, copied = lre.rescore(report, notes)
    assert copied == [] and rescored["dataset"] == "d" and rescored["hardware"] == {"cpus": 8}
    (arm,) = rescored["arms"]
    scores = (arm["coverage"], arm["relation_precision"], arm["relation_recall"])
    assert scores == (0.6667, 1.0, 0.3333)
    assert arm["skipped"] == ["m: ValueError: substring not found"]
    assert arm["untyped_endpoint_relations"] == 1
    measured = ("version", "notes_per_s", "cold_start_s", "cpu_s_per_note", "peak_rss_mb")
    assert {k: arm[k] for k in measured} == {k: stored[k] for k in measured}
    assert arm["chat_replies"] == stored["chat_replies"]
    assert list(arm)[: len(stored)] == list(stored), "stored fields keep their place"
    assert lre.rescore(rescored, notes) == (rescored, [])


@pytest.mark.parametrize("run", ["chat", "loom_extract"])
def test_a_committed_run_file_agrees_with_what_its_stored_output_scores(run: str) -> None:
    report = json.loads(_committed(run).read_text())
    rescored, copied = lre.rescore(report, lre.load_notes(lre.FIXTURE))
    assert copied == []
    for stored, arm in zip(report["arms"], rescored["arms"], strict=True):
        assert {k: arm[k] for k in stored} == stored
        assert arm["relation_recall"] is not None and arm["notes"] == stored["notes"]


def test_the_committed_retirement_file_agrees_with_what_its_reads_judge() -> None:
    report = json.loads(_committed("retire").read_text())
    rescored, copied = lre.rescore(report, lre.load_notes(lre.FIXTURE))
    assert copied == [] and rescored["settle_s"] == report["settle_s"]
    assert len(rescored["check_retire"]) == len(report["check_retire"]) > 0
    for stored, entry in zip(report["check_retire"], rescored["check_retire"], strict=True):
        assert {k: entry[k] for k in stored} == stored
        assert set(lre.RETIRE_STEPS) <= set(entry)
        assert entry["delete"] == (not entry["reads"]["delete"]["triples"])
        assert entry["delete_walk"] == (not entry["reads"]["delete"]["traverse"])


def test_an_arm_that_cannot_be_rescored_is_copied_unchanged_and_named() -> None:
    notes = lre.load_notes(lre.FIXTURE)
    stated = json.loads(_committed("loom_stated").read_text())
    rescored, copied = lre.rescore(stated, notes)
    assert rescored == stated
    assert len(copied) == 1 and copied[0].startswith("loom-stated: ")
    assert "typed entities" in copied[0]

    spans = json.loads(_committed("gliner2_large_run1").read_text())
    down = {"arm": "chat", "available": False, "reason": "no --chat-model", "coverage": 0.0}
    short = _stored_chat_arm([GOLD], [])
    report = {**spans, "arms": [*spans["arms"], down, short]}
    rescored, copied = lre.rescore(report, [GOLD])
    assert rescored == report
    assert [line.split(": ", 1)[0] for line in copied] == ["spans", "chat", "chat"]
    assert "0 stored replies for the 1 notes" in copied[2]


def test_rescore_writes_the_file_it_is_given_and_names_what_it_copied(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(source: str) -> tuple[dict[str, object], str]:
        out = tmp_path / f"{source}.json"
        argv = ["lre", "--rescore", str(_committed(source)), "--out", str(out)]
        monkeypatch.setattr(sys, "argv", argv)
        assert lre.main() == 0
        return json.loads(out.read_text()), capsys.readouterr().out

    notes = lre.load_notes(lre.FIXTURE)
    for source in ("chat", "loom_stated", "retire"):
        written, printed = run(source)
        expected, copied = lre.rescore(json.loads(_committed(source).read_text()), notes)
        assert written == expected
        assert ("copied unchanged: loom-stated: " in printed) == bool(copied)
        assert ("| passing |" in printed) == (source == "retire")
    stored = _committed("loom_stated").read_text()
    assert (tmp_path / "loom_stated.json").read_text() == stored, "the run's own layout"
