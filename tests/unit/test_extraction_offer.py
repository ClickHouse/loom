"""Extraction offers an input at most 20 entity types and 20 verbs: every one in name order
while all fit, so every input of a namespace gets the same system prompt; past the cap,
those the input names first, by name or alias, then the parent types of those, then the
rest by name, in a block that ends the user prompt."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.identity.domain import ontology_layers as layers
from server.identity.domain.ontology_offer import NO_OFFER, Offer, OfferedType, offer
from server.memory.app import pipeline
from server.memory.app.extract.prompts import (
    ENTITY_TYPES_HEADER,
    _build_extraction_user_prompt,
    entity_types_block,
    offer_blocks,
    offered_type_line,
)
from server.memory.app.extract.sweep import _coverage_sweep
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.ch_fake import RecordingCH
from tests.unit.llm_fake import ScriptedLLM
from tests.unit.test_coverage_sweep import FIRST, MSGS, _Client
from tests.unit.test_ontology_layers import _row

_FIXED_LINE = "The entity types and verbs for this input are listed with it."


def _type(name: str, **fields: Any) -> dict[str, Any]:
    return _row(name, "accepted", kind="entity_type", **fields)


def _snap(*rows: dict[str, Any]) -> layers.OntologySnapshot:
    return layers.derive(layers.build_base(), rows)


def _types(n: int, **fields_by_name: dict[str, Any]) -> list[dict[str, Any]]:
    """`n` accepted types `type_00` onwards, with `fields_by_name` on the ones named."""
    return [_type(f"type_{i:02}", **fields_by_name.get(f"type_{i:02}", {})) for i in range(n)]


def _names(types: tuple[OfferedType, ...]) -> list[str]:
    return [t.name for t in types]


def test_while_everything_fits_every_input_is_offered_everything_in_name_order() -> None:
    snap = _snap(
        _type("team"),
        _type("service", description="A deployed service.", aliases=["svc"]),
        _row("owns", "accepted"),
        _row("depends_on", "accepted"),
    )
    got = offer(snap, "The team owns the svc.")
    assert got == Offer(
        types=(
            OfferedType("service", "A deployed service.", ("svc",), ""),
            OfferedType("team", "", (), ""),
        ),
        verbs=("depends_on", "owns"),
        per_input=False,
    )
    # Another input, or none, gets the same offer, so the system prompt stays the same.
    assert offer(snap, "Nothing named here.") == offer(snap, "") == got
    system, user = offer_blocks(got)
    assert system == entity_types_block(got.types, got.verbs) and user == ""


def test_a_namespace_without_a_type_is_offered_nothing() -> None:
    assert offer(_snap(), "anything") == NO_OFFER
    assert offer(_snap(_row("owns", "accepted")), "the team owns it") == NO_OFFER
    assert offer_blocks(NO_OFFER) == ("", "")


def test_past_the_cap_the_named_types_come_first_then_their_parent_types_then_the_rest() -> None:
    snap = _snap(
        *_types(
            25,
            type_23={"parent_type": "type_05"},
            type_05={"parent_type": "type_02"},
            type_21={"aliases": ["ledger"]},
        )
    )
    got = offer(snap, "The ledger feeds type_23, and type_23 runs on type_24.")
    # In the order the text names them, the alias of type_21 first; each once.
    first = ["type_21", "type_23", "type_24", "type_05", "type_02"]
    rest = [f"type_{i:02}" for i in range(25) if f"type_{i:02}" not in first]
    assert _names(got.types) == first + rest[:15]
    assert got.per_input and got.verbs == ()


def test_a_parent_type_the_input_names_keeps_its_place() -> None:
    snap = _snap(*_types(25, type_23={"parent_type": "type_05"}))
    got = offer(snap, "type_05 and type_23")
    assert _names(got.types)[:3] == ["type_05", "type_23", "type_00"]


def test_past_the_cap_an_input_naming_nothing_is_offered_the_first_by_name() -> None:
    got = offer(_snap(*_types(25)), "Nothing named here.")
    assert _names(got.types) == [f"type_{i:02}" for i in range(20)] and got.per_input


def test_past_the_cap_the_named_verbs_come_first_by_name_or_alias() -> None:
    verbs = [_row(f"verb_{i:02}", "accepted") for i in range(24)]
    verbs.append(_row("owned_by", "accepted", aliases=["belongs to"]))
    snap = _snap(_type("service"), *verbs)
    got = offer(snap, "The repo belongs to the team, and verb_17 holds.")
    assert got.verbs == ("owned_by", "verb_17", *(f"verb_{i:02}" for i in range(19) if i != 17))
    # The types all fit, but the offer is the input's own: it ends the user prompt.
    assert _names(got.types) == ["service"] and got.per_input


def test_every_alias_matches_and_the_first_three_are_shown() -> None:
    aliases = ["pay", "billing", "checkout", "till"]
    snap = _snap(*_types(25, type_24={"aliases": aliases, "description": "Takes  money."}))
    got = offer(snap, "The till is down.")
    assert got.types[0] == OfferedType(
        "type_24", "Takes  money.", ("pay", "billing", "checkout"), ""
    )
    assert offered_type_line(got.types[0]) == (
        "  - type_24 (also: pay, billing, checkout): Takes money."
    )


@pytest.mark.parametrize(
    ("offered", "line"),
    [
        (OfferedType("svc", "", (), ""), "  - svc"),
        (OfferedType("svc", "Runs.", (), ""), "  - svc: Runs."),
        (OfferedType("api", "", (), "svc"), "  - api (a kind of svc)"),
        (
            OfferedType("api", "An\nAPI.", ("rest",), "svc"),
            "  - api (a kind of svc; also: rest): An API.",
        ),
    ],
)
def test_an_offered_types_line_names_its_parent_type_and_aliases(
    offered: OfferedType, line: str
) -> None:
    assert offered_type_line(offered) == line


def test_the_input_is_read_up_to_the_match_limit() -> None:
    snap = _snap(*_types(25))
    got = offer(snap, "x " * 10_000 + "type_24")
    assert _names(got.types)[0] == "type_00"


def test_past_the_cap_the_block_ends_the_user_prompt_and_the_system_prompt_is_shared() -> None:
    snap = _snap(*_types(25))
    one, other = offer(snap, "type_24"), offer(snap, "type_23")
    (system, block), (system_other, block_other) = offer_blocks(one), offer_blocks(other)
    assert system == system_other and _FIXED_LINE in system and ENTITY_TYPES_HEADER in system
    assert "type_" not in system
    assert block == entity_types_block(one.types, one.verbs) and block != block_other
    messages: list[dict[str, object]] = [{"role": "user", "content": "type_24"}]
    user = _build_extraction_user_prompt(messages, None, None, None, types_input=block)
    assert user == _build_extraction_user_prompt(messages, None, None, None) + block


@pytest.mark.asyncio
async def test_the_sweep_ends_each_user_prompt_with_the_inputs_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(["{}"])
    monkeypatch.setattr("server.memory.app.extract.sweep.get_llm_client", lambda: client)
    await _coverage_sweep(
        MSGS,
        FIRST,
        base_prompt="SYS",
        operator_policy="",
        types_block="",
        types_input="\nTHE BLOCK\n",
        observation_date=None,
        last_messages=None,
        max_tokens=512,
        min_chars=40,
        max_turns=60,
    )
    assert client.calls[0]["user"].endswith("\nTHE BLOCK\n")


def _offers(monkeypatch: pytest.MonkeyPatch, snap: layers.OntologySnapshot) -> None:
    from server.identity.app import namespace_ontology

    async def load_snapshot(org: str, namespace: str) -> layers.OntologySnapshot:
        return snap

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)


@pytest.mark.asyncio
async def test_an_ingest_is_offered_the_types_its_messages_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offers(monkeypatch, _snap(*_types(25)))
    state = WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        messages=[
            {"role": "user", "content": "type_22 is down."},
            {"role": "assistant", "content": "type_09 depends on it."},
        ],
    )
    await pipeline._read_ontology(state)
    assert _names(state.offer.types)[:2] == ["type_22", "type_09"] and state.offer.per_input


@pytest.mark.asyncio
async def test_past_the_cap_an_ingests_model_call_gets_the_block_after_the_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    RecordingCH(strict=False).install(monkeypatch)
    _offers(monkeypatch, _snap(*_types(25)))
    llm = ScriptedLLM([json.dumps({"facts": []})], repeat_last=True)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    state = WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        messages=[{"role": "user", "content": "type_24 is down."}],
        coverage_sweep=False,
        llm_cache=False,
    )
    await pipeline._step_llm_extract(state, {})
    call = llm.calls[0]
    assert _FIXED_LINE in call.system and "  - type_" not in call.system
    assert call.user.endswith(entity_types_block(state.offer.types, state.offer.verbs))
    assert "  - type_24\n" in call.user
