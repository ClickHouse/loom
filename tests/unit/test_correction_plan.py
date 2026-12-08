"""The rules of a correction's change plan: what supports an item, the bounds, the
hash, the repeated close, and the passage a found citation is served with."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import pydantic
import pytest

from server.knowledge.api.models_corrections import (
    CorrectionPlanItem,
    CorrectionPlanItemServed,
    CorrectionPlanTarget,
)
from server.knowledge.app import correction_plan as plans
from server.knowledge.domain import citation_pointer
from server.knowledge.domain import correction_plan as rules
from server.knowledge.domain.citations import PASSAGE_AROUND, compared_text, locate_each, passage
from server.knowledge.domain.corrections import MAX_REPORT_ID_CHARS, CorrectionRefused
from server.operations.registry import ALL_OPERATIONS

MEMORY_ID = "11111111-1111-4111-8111-111111111111"
SHA = "a" * 64
TOKEN = f"0:32:{'b' * 64}"


def _reference(**changed: Any) -> dict[str, Any]:
    kept = {"kind": "document", "namespace": "kb", "key": "handbook", "version": 3}
    return {**kept, "sha256": SHA, "doc_sha256": SHA, "recheck": [TOKEN], "missed": 0, **changed}


def _item(name: str = "price", **changed: Any) -> dict[str, Any]:
    target = {"memory_id": MEMORY_ID, "version": 7, "content_sha256": SHA}
    target |= {"memory_key": "", "memory_type": "semantic"}
    target |= {"agent": "-", "user_id": "-", "session_id": "-"}
    item = {"item": name, "action": "revise", "target": target, "value": "The plan is $12."}
    return {**item, "citations": [], "conflicting": [], "supports": [], "resolves": [], **changed}


def _add(name: str, key: str, **target: Any) -> dict[str, Any]:
    item = _item(name, action="add")
    item["target"] = {**item["target"], "memory_id": "", "version": 0, "content_sha256": ""}
    item["target"] |= {"memory_key": key, **target}
    return item


def _stored(item: dict[str, Any], *references: dict[str, Any]) -> dict[str, Any]:
    target = {**item["target"], "memory_key": item["target"]["memory_key"] or "pricing/plan"}
    return rules.stored_item(item, target, list(references))


@pytest.mark.parametrize("kind", ["run", "reflection", "gap", "memory", "document"])
def test_a_hypothesis_alone_is_refused(kind: str) -> None:
    """Fails when an item supported only by a run, a reflection, a gap, a memory or a
    document passes: none of them is evidence."""
    ident = MEMORY_ID if kind == "memory" else "x1"
    missed = _reference(recheck=[], missed=2, sha256="", doc_sha256="")
    assert not rules.supported([missed], [f"{kind}:{ident}"])
    with pytest.raises(CorrectionRefused) as refused:
        rules.check_supported("price", [missed], [f"{kind}:{ident}"])
    assert refused.value.reason == "unsupported" and "'price'" in str(refused.value)


def test_a_report_or_a_found_citation_supports_an_item() -> None:
    assert rules.supported([], ["run:r1", "report:rep-1"])
    assert rules.supported([_reference()], [])
    # A plan whose every citation was missed rests on its report.
    assert rules.supported([_reference(recheck=[], missed=1)], ["report:rep-1"])
    assert not rules.supported([], [])
    rules.check_supported("price", [_reference()], [])


def test_the_plan_hash_changes_with_any_item_field_and_not_with_key_order() -> None:
    """Fails when a changed value, target, reference or item order keeps the hash, or
    a reordered JSON key changes it."""
    first = _stored(_item("a", supports=["report:r1"], resolves=["r1"]), _reference())
    second = _stored(_add("b", "pricing/new"))
    base = rules.plan_sha256(rules.canonical([first, second]))
    assert len(base) == 64

    def changed(path: list[Any], value: Any) -> str:
        items = copy.deepcopy([first, second])
        at: Any = items
        for step in path[:-1]:
            at = at[step]
        at[path[-1]] = value
        return rules.plan_sha256(rules.canonical(items))

    for path, value in (
        ([0, "value"], "The plan is $13."),
        ([0, "item"], "a2"),
        ([0, "target", "version"], 8),
        ([0, "target", "content_sha256"], "c" * 64),
        ([0, "citations", 0, "version"], 4),
        ([0, "citations", 0, "recheck"], []),
        ([0, "supports"], ["report:r2"]),
        ([0, "conflicting"], ["run:r9"]),
        ([0, "resolves"], []),
        ([1, "target", "memory_key"], "pricing/other"),
        ([1, "action"], "revise"),
    ):
        assert changed(path, value) != base, path
    assert rules.plan_sha256(rules.canonical([second, first])) != base
    reordered = [dict(reversed(list(item.items()))) for item in (first, second)]
    reordered[0]["target"] = dict(reversed(list(first["target"].items())))
    assert rules.plan_sha256(rules.canonical(reordered)) == base
    # The hash is over the stored text: the UTF-8 bytes of the canonical JSON.
    text = json.dumps([first, second], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert rules.canonical([first, second]) == text
    assert rules.stored_items(text) == [first, second] and rules.stored_items("") == []


def test_a_value_that_is_not_utf8_and_references_past_the_row_bound_are_refused() -> None:
    with pytest.raises(CorrectionRefused):
        rules.canonical([_stored(_item(value="\ud800"))])
    wide = [_reference(key="k" * 1000, version=n) for n in range(20)]
    with pytest.raises(CorrectionRefused) as refused:
        rules.canonical([_stored(_item(), *wide)])
    assert refused.value.reason == "references_too_large"
    with pytest.raises(CorrectionRefused) as early:
        rules.check_keys(["k" * (citation_pointer.MAX_STORED_BYTES + 1)])
    assert early.value.reason == "references_too_large"


def test_a_plan_past_fifty_citations_or_four_namespaces_is_refused() -> None:
    cited = [object()] * 25
    rules.check_items([_item("a", citations=cited), {**_add("b", "k"), "citations": cited}], 50)
    over = {**_add("b", "k"), "citations": [*cited, object()]}
    with pytest.raises(CorrectionRefused) as many:
        rules.check_items([_item("a", citations=cited), over], 50)
    assert many.value.reason == "too_many_citations"
    rules.check_namespaces("home", [["home", "a"], ["b", "c"]], 4)
    with pytest.raises(CorrectionRefused) as wide:
        # The correction's own namespace counts, also when no citation names it.
        rules.check_namespaces("home", [["a", "b"], ["c", "d"]], 4)
    assert wide.value.reason == "too_many_namespaces"
    for size in (0, rules.MAX_ITEMS + 1):
        with pytest.raises(CorrectionRefused):
            rules.check_items([_add(f"i{n}", f"k{n}") for n in range(size)], 50)


def test_two_items_on_one_target_are_refused() -> None:
    for pair in (
        [_item("a"), _item("b")],
        [_add("a", "pricing/new"), _add("b", "pricing/new")],
    ):
        with pytest.raises(CorrectionRefused) as refused:
            rules.check_items(pair, 50)
        assert refused.value.reason == "duplicate_target" and "'b'" in str(refused.value)
        assert refused.value.item == "b"
    # The same key for another user is another row.
    rules.check_items([_add("a", "pricing/new"), _add("b", "pricing/new", user_id="u1")], 50)


@pytest.mark.parametrize("name", ["", "-a", ".a", "a b", "a/b", "é", "a" * 65, "a\n"])
def test_an_item_name_outside_the_pattern_is_refused(name: str) -> None:
    with pytest.raises(CorrectionRefused):
        rules.check_items([_item(name)], 50)
    rules.check_items([_item("A1_b.c-d"), _add("9", "k")], 50)
    with pytest.raises(CorrectionRefused):
        rules.check_items([_item("a"), _add("a", "k")], 50)


def test_a_target_of_another_form_or_type_is_refused() -> None:
    bad = [
        _item(target={**_item()["target"], "memory_id": "not-an-id"}),
        _item(target={**_item()["target"], "content_sha256": "abc"}),
        _item(target={**_item()["target"], "version": 0}),
        _add("a", ""),
        _add("a", "k", agent="*"),
        _add("a", "k", memory_id=MEMORY_ID),
        _item(supports=["nonsense"]),
        _item(conflicting=[f"run:r{n}" for n in range(rules.MAX_ITEM_REFS + 1)]),
    ]
    for item in bad:
        with pytest.raises(CorrectionRefused) as refused:
            rules.check_items([item], 50)
        assert refused.value.item == item["item"]
    for unsupported in (
        _add("a", "k", memory_type="definition"),
        _add("a", "k", memory_type="procedural"),
        _add("a", "definition/term"),
    ):
        with pytest.raises(CorrectionRefused) as refused:
            rules.check_items([unsupported], 50)
        assert refused.value.reason == "type_not_supported" and refused.value.item == "a"
        # The 422 names the item, as every refusal of a check does.
        assert plans._refused(refused.value).extra == {"reason": "type_not_supported", "item": "a"}


def test_a_report_is_resolved_only_by_a_revise_of_its_row() -> None:
    target = {"agent": "cli", "user_id": "-", "session_id": "-", "memory_key": "pricing/plan"}
    report = {"target_kind": "memory", "target_key": "pricing/plan"}
    report |= {"agent": "cli", "user_id": "-", "session_id": "-"}
    assert rules.resolves(report, [target])
    assert not rules.resolves({**report, "target_kind": "document"}, [target])
    assert not rules.resolves({**report, "target_key": "pricing/other"}, [target])
    assert not rules.resolves({**report, "agent": "other"}, [target])
    assert not rules.resolves({**report, "target_kind": "", "target_key": ""}, [target])
    assert not rules.resolves(report, [])
    assert rules.refuse_unresolved("a").reason == "report_not_resolved_by_plan"


def test_a_repeated_plan_is_the_stored_one_only_when_nothing_differs() -> None:
    asked = [_item("a", supports=["report:r1"]), _add("b", "pricing/new")]
    stored = [_stored(asked[0], _reference()), _stored(asked[1])]
    cited = [[("kb", "handbook", 3), ("kb", "handbook", 3)], []]
    assert rules.same_plan(stored, asked, cited)
    assert not rules.same_plan(stored, asked, [[("kb", "handbook", 4)], []])
    assert not rules.same_plan(stored, asked, [[], []])
    assert not rules.same_plan(stored, asked[:1], cited[:1])
    for field, value in (("value", "other"), ("supports", []), ("item", "a2")):
        assert not rules.same_plan(stored, [{**asked[0], field: value}, asked[1]], cited)
    moved = {**asked[0], "target": {**asked[0]["target"], "version": 8}}
    assert not rules.same_plan(stored, [moved, asked[1]], cited)


def test_readers_and_named_references() -> None:
    assert rules.readers({"user_id": "-", "session_id": "-"}) == "namespace"
    assert rules.readers({"user_id": "u1", "session_id": "-"}) == "user"
    assert rules.readers({"user_id": "-", "session_id": "s1"}) == "user"
    item = _item(supports=["document:docs/a.md@3", "report:r1"], conflicting=["run:r2"])
    assert rules.named_refs([item]) == ["document:docs/a.md", "report:r1", "run:r2"]
    assert rules.report_ids(item["supports"]) == ["r1"]


def test_stored_references_are_read_as_untrusted_text() -> None:
    """Fails when a stored item of another shape yields a reference the quote check
    would be sent."""
    assert rules.references({"citations": [_reference()]}, "kb") == [_reference()]
    for held in (None, [], "x", [{"kind": "document"}], [_reference(recheck=["1:2:zz"])]):
        assert rules.references({"citations": held}, "kb") == []
    assert rules.references({}, "kb") == []


def test_references_at_the_row_bound_with_addresses_outside_ascii_are_read_whole() -> None:
    """Fails when an item whose references the plan stored is read with none: the
    bound is held on the stored text, never on another encoding of it."""
    held = [_reference(key="\u6587" * 120 + str(n), version=n + 1) for n in range(24)]
    item = _stored(_item(), *held)
    stored = json.dumps(held, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # Within 5% of the bound as stored, and past it with spaces and ASCII escapes.
    assert (
        0.95 * citation_pointer.MAX_STORED_BYTES
        < len(stored.encode())
        <= (citation_pointer.MAX_STORED_BYTES)
    )
    assert len(json.dumps(held)) > citation_pointer.MAX_STORED_BYTES
    (kept,) = rules.stored_items(rules.canonical([item]))
    assert rules.references(kept, "kb") == held


def test_a_refused_read_stops_the_others() -> None:
    """Fails when a read that raised leaves another one running after `_each` answered."""
    stopped: list[str] = []

    async def refused() -> None:
        raise ValueError("refused")

    async def slow() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append("slow")
            raise

    async def scenario() -> None:
        with pytest.raises(ValueError, match="refused"):
            await plans._each([slow, refused, slow])
        # Before the loop closes, which would cancel what is left.
        assert stopped == ["slow", "slow"]

    asyncio.run(scenario())


def test_a_target_version_is_a_number_or_its_decimal_text() -> None:
    """Fails when a caller whose numbers round above 2^53 cannot name the version as
    text, or when the served target's version is anything but an integer."""
    version = 1765190000123456789
    assert CorrectionPlanTarget(version=str(version)).version == version
    assert CorrectionPlanTarget(version=version).version == version
    for bad in ("1.5", "-1", "\u0661", str(2**64), -1):
        with pytest.raises(pydantic.ValidationError):
            CorrectionPlanTarget(version=bad)
    sent = CorrectionPlanTarget.model_json_schema()["properties"]["version"]
    assert {kind["type"] for kind in sent["anyOf"]} == {"integer", "string"}
    served = CorrectionPlanItemServed.model_json_schema()["$defs"]["CorrectionPlanTargetServed"]
    assert served["properties"]["version"]["type"] == "integer"
    assert "version_text" in served["properties"]


def test_a_resolves_entry_is_held_to_a_report_ids_length() -> None:
    item = {"item": "a", "action": "add", "target": {"memory_key": "k"}, "value": "v"}
    CorrectionPlanItem(**item, resolves=["r" * MAX_REPORT_ID_CHARS])
    with pytest.raises(pydantic.ValidationError):
        CorrectionPlanItem(**item, resolves=["r" * (MAX_REPORT_ID_CHARS + 1)])


def test_every_op_that_answers_a_correction_prices_the_plan_it_serves() -> None:
    """Fails when an op whose answer holds a correction, which is served with its plan
    and that plan's quote check, declares no budget for the shape that check notes."""
    serving = [op for op in ALL_OPERATIONS if "correction" in op.output_model.model_fields]
    assert sorted(op.name.rsplit(".", 1)[1] for op in serving) == [
        "cancel",
        "checkpoint",
        "close",
        "get",
        "open",
    ]
    for op in serving:
        assert set(op.shape_budgets_p99_ms) == {plans.PLAN_SHAPE}, op.name
        assert op.shape_budgets_p99_ms[plans.PLAN_SHAPE] > op.budget_p99_ms, op.name


def test_a_passage_is_cut_at_word_boundaries_and_its_span_selects_the_quote() -> None:
    """Fails when a span does not select the quoted words, the passage starts or ends
    inside a word, or it reaches further than the bound either side."""
    words = " ".join(f"word{n:04d}" for n in range(200))
    text = compared_text(f"{words} The plan costs twelve dollars a month. {words}")
    quote = "plan costs twelve dollars"
    [(token, _)] = locate_each(text, [quote])
    shown, [[start, end]] = passage(text, token)
    assert shown[start:end] == quote
    assert start <= PASSAGE_AROUND and len(shown) - end <= PASSAGE_AROUND
    assert shown.startswith("word") and shown[-1].isdigit() and len(shown.split()[0]) == 8
    assert shown in text and len(shown) > len(quote) + PASSAGE_AROUND
    # A short text is its own passage, and a quote at an end has no context there.
    brief = compared_text("The plan costs twelve dollars a month.")
    [(whole, _)] = locate_each(brief, ["The plan costs twelve"])
    assert passage(brief, whole) == (brief, [[0, 21]])
    # One word longer than the bound either side leaves the quote alone.
    solid = compared_text("x" * 600 + " the quoted words here " + "y" * 600)
    [(mid, _)] = locate_each(solid, ["the quoted words here"])
    assert passage(solid, mid) == ("the quoted words here", [[0, 21]])


_ADD_ROW = {"org": "acme", "namespace": "shared"}


def _add_item(user_id: str) -> dict[str, Any]:
    target = {"agent": "a", "user_id": user_id, "session_id": "-", "memory_key": "fact/price"}
    return {"action": "add", "target": target}


def _reader(**claims: Any) -> Any:
    from server.auth.jwt import AuthInfo

    return AuthInfo(
        subject="sa:bot",
        org="acme",
        namespaces=("shared",),
        roles=(),
        is_service_account=True,
        **claims,
    )


@pytest.mark.parametrize(
    ("claims", "user_id"),
    [
        # A token pinned to one user reads its own row where the target names nobody.
        ({"read_user_id": "u1"}, "-"),
        # A token pinned to one user is refused another user's key.
        ({"read_user_id": "u1"}, "u2"),
        # A token whose ceiling is one user's rows cannot read a key that names nobody.
        ({"read_scope": "own_user"}, "-"),
    ],
)
def test_an_add_read_by_a_token_narrowed_away_from_its_key_cannot_tell(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, str], user_id: str
) -> None:
    """Fails when a narrowed reader is told whether the key holds a row from a read of
    another key than the item's, or when its read of the plan raises."""
    from server.memory.app import handlers

    async def never(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the key was read for a reader who cannot read it as named")

    monkeypatch.setattr(handlers, "current_auth", lambda: _reader(**claims))
    monkeypatch.setattr(handlers, "readable_version", never)
    assert asyncio.run(plans._existing(_ADD_ROW, _add_item(user_id))) == (None, None)


@pytest.mark.parametrize(
    ("claims", "user_id", "held"),
    [
        ({}, "-", False),
        ({}, "u2", True),
        # The pinned user's own key is read as named.
        ({"read_user_id": "u1"}, "u1", True),
        ({"read_scope": "own_user"}, "u1", False),
    ],
)
def test_an_add_read_as_named_says_whether_its_key_holds_a_row(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, str], user_id: str, held: bool
) -> None:
    """Fails when a reader whose token reads the item's own key is not told whether the
    key holds a row now, or when the read names another identity than the item's."""
    from server.memory.app import handlers

    read: list[tuple[str, str, str, str, bool]] = []

    async def version(key: Any, *, exact: bool = False) -> object | None:
        read.append((key.agent, key.user_id, key.session_id, key.memory_key, exact))
        return object() if held else None

    monkeypatch.setattr(handlers, "current_auth", lambda: _reader(**claims))
    monkeypatch.setattr(handlers, "readable_version", version)
    assert asyncio.run(plans._existing(_ADD_ROW, _add_item(user_id))) == (None, held)
    assert read == [("a", user_id, "-", "fact/price", True)]
